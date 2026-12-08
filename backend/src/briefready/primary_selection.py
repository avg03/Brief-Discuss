"""Rank versioned questions using only current coverage and prior asks."""

from collections import Counter
from time import perf_counter

from briefready.primary_catalog import PrimaryQuestion, load_questions, load_slots
from briefready.question_scoring import ScoredDecision

PREFIX = "primary_slot:"
_UNCERTAINTY = {"unknown": 1.0, "partial": 0.5, "conditional": 0.45, "conflicting": 0.8}


def simulation_ready(state: dict) -> bool:
    active = active_capabilities(state)
    if not (state["domains"] or active):
        return False
    slots = state["slots"]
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
    current = state["slots"]
    active = active_capabilities(state)
    blocked = {key for key, data in state["capabilities"].items() if data["status"] in {"excluded", "conflicting"}}
    prior = Counter(item["adaptive_question"] for item in asked)
    prior_targets = Counter(key for item in asked for key in item["targets"])
    rows = []
    for question in bank.questions:
        reason = None
        available = [target for target in question.targets if not slots[target.slot].capabilities
                     or set(slots[target.slot].capabilities) & active]
        if prior[question.id] >= question.max_asks:
            reason = "already_asked"
        elif "all" not in question.domains and not state["domains"].keys() & set(question.domains):
            reason = "inactive_domain"
        elif (not set(question.requires) <= active or (question.any_capability and not set(question.any_capability) & active)
              or set(question.excludes) & (active | blocked)):
            reason = "inactive_capability"
        elif any(current.get(key, {}).get("status") != "filled" for key in question.prerequisites):
            reason = "prerequisite_pending"
        if not available:
            reason = reason or "inactive_capability"
        values = {item.slot: uncertainty(current.get(item.slot, {})) for item in available}
        if not any(values.values()):
            reason = reason or "covered_or_deferred"
        gain = sum(slots[item.slot].importance * values[item.slot] * item.effectiveness for item in available)
        penalty = 0.70 * sum(not value for value in values.values())
        penalty += 0.8 * sum(prior_targets[key] for key, value in values.items() if value > 0)
        adaptive = gain * question.priority / question.effort - penalty
        score = question.priority if strategy == "fixed" else adaptive
        rows.append(ScoredDecision(rule_id=PREFIX + question.id, groups=[question.group], score=round(score, 6),
                    components={"coverage_gain": gain, "redundancy": penalty, "adaptive_score": adaptive},
                    critical_blocker=any(slots[item.slot].required_for_simulation for item in available),
                    eligibility=reason or ("below_threshold" if adaptive < minimum else "eligible")))
    rows.sort(key=lambda row: (-row.score, row.rule_id))
    winner = next((row for row in rows if row.eligibility == "eligible"), None)
    selected = next((item for item in bank.questions if winner and PREFIX + item.id == winner.rule_id), None)
    return selected, rows, (perf_counter() - start) * 1000
