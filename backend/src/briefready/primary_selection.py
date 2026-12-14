"""Rank versioned questions using only current coverage and prior asks."""

from collections import Counter
import re
from time import perf_counter

from briefready.primary_catalog import PrimaryQuestion, load_questions, load_slots
from briefready.primary_state import reconciled_slots
from briefready.question_scoring import ScoredDecision

PREFIX = "primary_slot:"
_UNCERTAINTY = {"unknown": 1.0, "partial": 0.55, "conditional": 0.45, "conflicting": 0.85}
_SERVICE_DOMAINS = frozenset({"services", "fitness", "education", "professional"})
_OPERATIONAL_SLOTS = frozenset({
    "cancellation_policy", "booking_workflow", "payment_preferences", "user_roles_permissions",
    "scope_boundaries", "service_enquiries", "customer_journey", "order_fulfilment", "inventory_management",
})
_NEGATED_PRODUCT = re.compile(r"\b(?:not|no|without)\s+(?:physical\s+)?products?\b", re.I)


def business_context_profile(state: dict) -> dict:
    """Derive product/service/hybrid mode and offering terms from capabilities, domains, and evidence."""
    caps = state.get("capabilities") or {}
    active = {key for key, value in caps.items() if value.get("status") == "active"}
    blocked = {key for key, value in caps.items() if value.get("status") in {"excluded", "conflicting"}}
    domains = set((state.get("domains") or {}).keys())
    has_product = bool(active & {"fulfilment", "inventory"}) or (
        "ecommerce" in domains and "fulfilment" not in blocked and not (active & {"booking", "membership"})
    )
    has_service = bool(active & {"booking", "enquiries", "membership", "registration"}) or bool(
        domains & _SERVICE_DOMAINS
    ) or "fulfilment" in blocked
    if has_product and has_service:
        mode = "hybrid"
    elif has_product:
        mode = "product"
    elif has_service:
        mode = "service"
    else:
        mode = "general"

    slots = state.get("slots") or {}
    text_parts = []
    for key in ("business_context", "business_objective", "booking_workflow", "core_functionality", "product_catalogue"):
        for val in (slots.get(key) or {}).get("value", []):
            text_parts.append(str(val))
    corpus = _NEGATED_PRODUCT.sub("", " ".join(text_parts)).casefold()

    offering_singular = "service"
    offering_plural = "services"
    if mode == "product":
        offering_singular, offering_plural = "product", "products"
    elif re.search(r"\bevent packages?\b", corpus):
        offering_singular, offering_plural = "event package", "event packages"
    elif re.search(r"\bevents?\b", corpus):
        offering_singular, offering_plural = "event", "events"
    elif re.search(r"\brentals?\b|\bequipment\b", corpus):
        offering_singular, offering_plural = "rental", "rentals"
    elif "membership" in active or re.search(r"\bmemberships?\b", corpus):
        offering_singular, offering_plural = "membership", "memberships"
    elif re.search(r"\bappointments?\b", corpus):
        offering_singular, offering_plural = "appointment", "appointments"
    elif mode == "hybrid":
        offering_singular, offering_plural = "service or product", "services and products"

    return {
        "mode": mode,
        "active_capabilities": sorted(active),
        "excluded_capabilities": sorted(blocked),
        "domains": sorted(domains),
        "offering_singular": offering_singular,
        "offering_plural": offering_plural,
        "is_service_only": mode == "service",
    }


def simulation_ready(state: dict) -> bool:
    active = active_capabilities(state)
    if not (state["domains"] or active):
        return False
    slots = reconciled_slots(state)
    if slots.get("scope_boundaries", {}).get("status") in {"conflicting", "conditional"}:
        return False
    essential = [slot for slot in load_slots().slots if slot.required_for_simulation
                 and (not slot.capabilities or active.intersection(slot.capabilities))]
    return all(slots.get(slot.id, {}).get("status") == "filled" for slot in essential)


def active_capabilities(state: dict) -> set[str]:
    return {key for key, value in state["capabilities"].items() if value["status"] == "active"}


def uncertainty(value: dict) -> float:
    return _UNCERTAINTY.get(value.get("status", "unknown"), 0.0)


def rank_questions(state: dict, asked: list[dict], *, minimum: float = 1.0,
                   strategy: str = "adaptive") -> tuple[PrimaryQuestion | None, list[ScoredDecision], float]:
    start = perf_counter()
    bank = load_questions()
    slots = load_slots().by_id
    current = reconciled_slots(state)
    active = active_capabilities(state)
    blocked = {key for key, data in state["capabilities"].items() if data["status"] in {"excluded", "conflicting"}}
    profile = business_context_profile(state)
    mode = profile["mode"]
    domains = set((state.get("domains") or {}).keys())
    prior = Counter(item["adaptive_question"] for item in asked)
    prior_targets = Counter(key for item in asked for key in item["targets"])
    prior_groups = Counter(
        item.get("selection", {}).get("groups", [None])[0] for item in asked if item.get("selection")
    )
    downstream = Counter(prereq for q in bank.questions for prereq in q.prerequisites)
    rows = []
    for question in bank.questions:
        reason = None
        available = [target for target in question.targets if not slots[target.slot].capabilities
                     or set(slots[target.slot].capabilities) & active]
        if prior[question.id] >= question.max_asks:
            reason = "already_asked"
        elif ("all" not in question.domains and not domains & set(question.domains)) or (
            set(question.excludes_domains) & domains
        ):
            reason = "inactive_domain"
        elif (not set(question.requires) <= active
              or (question.any_capability and not set(question.any_capability) & active)
              or set(question.excludes) & (active | blocked)
              or (question.requires_modes and mode not in question.requires_modes)
              or mode in question.excludes_modes):
            reason = "inactive_capability"
        elif any(current.get(key, {}).get("status") != "filled" for key in question.prerequisites):
            reason = "prerequisite_pending"
        if not available:
            reason = reason or "inactive_capability"
        values = {item.slot: uncertainty(current.get(item.slot, {})) for item in available}
        if not any(values.values()):
            reason = reason or "covered_or_deferred"
        elif len(question.targets) > 1 and values.get(question.targets[0].slot, 0.0) == 0.0:
            # Suppress broad bundle questions once their primary target is already covered.
            reason = reason or "covered_or_deferred"

        unresolved = [item for item in available if values[item.slot] > 0]
        target_gains = sorted(
            (slots[item.slot].importance * values[item.slot] * item.effectiveness for item in unresolved),
            reverse=True,
        )
        info_gain = (target_gains[0] + 0.35 * sum(target_gains[1:])) if target_gains else 0.0
        capability_grounded = bool(question.requires or question.any_capability)
        max_importance = max((slots[item.slot].importance for item in unresolved), default=0)
        sim_required = any(slots[item.slot].required_for_simulation for item in unresolved)
        business_relevance = (
            1.2 if capability_grounded else
            1.0 if sim_required else
            0.85 if max_importance >= 3 else
            0.55
        )
        operational_impact = (max_importance / 5.0) + (
            0.25 if any(item.slot in _OPERATIONAL_SLOTS for item in unresolved) else 0.0
        )
        dependency_importance = min(1.0, sum(downstream[item.slot] for item in unresolved) / 2.0) * 0.6 + (
            0.4 if sim_required else 0.0
        )
        unresolved_coverage = (len(unresolved) / len(available)) if available else 0.0
        penalty = 0.80 * sum(not value for value in values.values())
        penalty += 1.20 * sum(prior_targets[key] for key, value in values.items() if value > 0)
        penalty += 0.25 * prior_groups.get(question.group, 0)
        adaptive = (
            (info_gain * business_relevance)
            * (1.0 + 0.35 * operational_impact + 0.25 * dependency_importance)
            * (0.7 + 0.3 * unresolved_coverage)
            * question.priority / question.effort
            - penalty
        )
        score = question.priority if strategy == "fixed" else adaptive
        rows.append(ScoredDecision(
            rule_id=PREFIX + question.id,
            groups=[question.group],
            score=round(score, 6),
            components={
                "coverage_gain": round(info_gain, 4),
                "business_relevance": round(business_relevance, 4),
                "operational_impact": round(operational_impact, 4),
                "dependency_importance": round(dependency_importance, 4),
                "unresolved_coverage": round(unresolved_coverage, 4),
                "redundancy": round(penalty, 4),
                "adaptive_score": round(adaptive, 4),
            },
            critical_blocker=sim_required,
            eligibility=reason or ("below_threshold" if adaptive < minimum else "eligible"),
        ))
    rows.sort(key=lambda row: (-row.score, row.rule_id))
    winner = next((row for row in rows if row.eligibility == "eligible"), None)
    selected = next((item for item in bank.questions if winner and PREFIX + item.id == winner.rule_id), None)
    return selected, rows, (perf_counter() - start) * 1000
