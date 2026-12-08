"""Project-specific heuristic scores, applied only after hard eligibility checks."""

import re

from pydantic import BaseModel

from briefready.planner import DecisionRule, DomainRules, PrimaryPolicy


class ScoredDecision(BaseModel):
    rule_id: str
    groups: list[str]
    score: float
    components: dict[str, float]
    critical_blocker: bool
    eligibility: str = "eligible"
    selected: bool = False


def exclusion(rule: DecisionRule, capabilities: set[str], answered: set[str],
              deferred: set[str], already_open: set[str]) -> str | None:
    if rule.owner not in {"client", "joint"}:
        return "freelancer_owned"
    if rule.id in answered:
        return "resolved"
    if rule.id in deferred:
        return "deferred"
    if rule.id in already_open:
        return "already_open"
    if not set(rule.requires_all) <= capabilities:
        return "inactive_scope"
    if rule.requires_any and not set(rule.requires_any).intersection(capabilities):
        return "inactive_scope"
    if set(rule.excludes_any).intersection(capabilities):
        return "excluded_scope"
    if not set(rule.after_answered) <= answered:
        return "prerequisite_pending"
    return None


def score_questions(
    rules: DomainRules, *, capabilities: set[str], answered: set[str], deferred: set[str],
    already_open: set[str], intent_text: str, uncertain: set[str] | None = None,
    asked_count: int = 0, profile_asked_count: int = 0, policy: PrimaryPolicy | None = None,
    permitted: set[str] | None = None,
    simulation_first: bool = False,
) -> tuple[list[DecisionRule], list[ScoredDecision]]:
    policy = policy or rules.policy
    intent = " ".join(intent_text.casefold().split())
    covered_groups = {group for rule in rules.decisions if rule.id in answered | deferred | already_open
                      for group in rule.groups}
    scored: list[ScoredDecision] = []
    by_id = {rule.id: rule for rule in rules.decisions}
    for rule in rules.decisions:
        reason = exclusion(rule, capabilities, answered, deferred, already_open)
        if reason is None and permitted is not None and rule.id not in permitted:
            reason = "optional_refinement"
        if reason is None and ((rule.profile and profile_asked_count >= policy.max_profile_questions)
                               or (not rule.profile and asked_count >= policy.max_questions)):
            reason = "question_budget_reached"
        hit = any(re.search(r"\b" + re.escape(word.casefold()) + r"\b", intent) for word in rule.keywords)
        specific = bool(rule.requires_all or rule.requires_any)
        relevance = min(1.0, (0.8 if specific and reason not in {"inactive_scope", "excluded_scope"}
                              else 0.45 if rule.core else 0.55 if hit else 0.0) + (0.2 if hit else 0))
        if not rule.core and not specific and not hit and reason in {None, "prerequisite_pending"}:
            reason = "low_relevance"
        components = {
            "relevance": relevance, "uncertainty": 1.0 if rule.id in (uncertain or set()) else 0.7,
            "impact": rule.impact,
            "dependency_value": min(1.0, sum(rule.id in other.after_answered
                and other.id not in answered | deferred for other in rules.decisions) / 3),
            "coverage_gain": sum(group not in covered_groups for group in rule.groups) / len(rule.groups),
            "burden": rule.burden, "redundancy": 0.0,
        }
        score = sum(value * getattr(policy.weights, name) * (-1 if name in {"burden", "redundancy"} else 1)
                    for name, value in components.items())
        if simulation_first:
            importance = 1.0 if rule.critical else (1 + components["dependency_value"]) / 2
            information_gain = (components["coverage_gain"] + components["uncertainty"]) / 2
            weights = policy.simulation_weights
            score = (weights.importance * importance + weights.information_gain * information_gain
                     + weights.scope_impact * rule.impact + weights.business_relevance * relevance
                     - policy.weights.burden * rule.burden)
        scored.append(ScoredDecision(rule_id=rule.id, groups=rule.groups, score=round(score, 6),
            components=components, critical_blocker=rule.critical and relevance >= 0.65,
            eligibility=reason or ("below_threshold" if score < policy.minimum_score else "eligible")))
    selected: list[DecisionRule] = []
    remaining = policy.group_size
    used_groups: set[str] = set()
    while len(selected) < remaining:
        candidates = []
        for row in scored:
            rule = by_id[row.rule_id]
            if row.eligibility != "eligible" or row.selected:
                continue
            selected_of_kind = sum(item.profile == rule.profile for item in selected)
            allowance = (policy.max_profile_questions - profile_asked_count if rule.profile
                         else policy.max_questions - asked_count)
            if selected_of_kind >= allowance:
                continue
            if any(rule.id in other.after_answered or other.id in rule.after_answered for other in selected):
                continue
            redundancy = len(set(rule.groups) & used_groups) / len(rule.groups)
            score = row.score - redundancy * policy.weights.redundancy
            candidates.append((row, score, redundancy))
        if not candidates:
            break
        row, score, redundancy = min(candidates, key=lambda value: (
            not by_id[value[0].rule_id].profile,
            by_id[value[0].rule_id].profile_order if by_id[value[0].rule_id].profile else 0,
            not value[0].critical_blocker, -value[1], value[0].rule_id))
        row.selected = True
        row.score = round(score, 6)
        row.components["redundancy"] = redundancy
        selected.append(by_id[row.rule_id])
        used_groups.update(row.groups)
    selected = [rule.model_copy(update={"prompt": next((text for cap, text in sorted(rule.variants.items())
                if cap in capabilities), rule.prompt)}) for rule in selected]
    return selected, scored
