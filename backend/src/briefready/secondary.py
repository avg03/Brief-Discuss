"""Bounded secondary clarification using the same decision eligibility rules."""

from pydantic import BaseModel, Field

from briefready.dependency_graph import normalized_question
from briefready.freelancer_v3 import finding_order
from briefready.simulation import Finding


class SecondaryProgress(BaseModel):
    rounds_used: int = Field(ge=0)
    questions_asked: int = Field(ge=0)
    stopped: bool = False
    resolved: set[str] = Field(default_factory=set)
    deferred: set[str] = Field(default_factory=set)


class SecondaryPolicy(BaseModel):
    max_rounds: int = Field(default=1, ge=1)
    max_questions: int = Field(default=3, ge=1)
    group_size: int = Field(default=3, ge=1)


def next_secondary_questions(
    findings: list[Finding],
    progress: SecondaryProgress,
    policy: SecondaryPolicy = SecondaryPolicy(),
) -> list[Finding]:
    if progress.stopped or progress.rounds_used >= policy.max_rounds:
        return []
    remaining = policy.max_questions - progress.questions_asked
    if remaining <= 0:
        return []
    eligible = [
        finding
        for finding in findings
        if finding.owner in {"client", "joint"}
        and not finding.blocked_by
        and not finding.deferred
        and finding.decision_id not in progress.resolved
        and finding.decision_id not in progress.deferred
    ]
    if any(finding.priority is not None for finding in eligible):
        eligible.sort(key=finding_order)
    selected = []
    seen_decisions: set[str] = set()
    used_wording = set()
    groups = set()
    severity_bias = {"high": -0.10, "medium": -0.05, "low": 0.05}
    limit = min(remaining, policy.group_size)
    while eligible and len(selected) < limit:
        eligible_order = {finding.decision_id: index for index, finding in enumerate(eligible)}

        def choice_key(finding: Finding) -> tuple:
            group = (finding.capability, finding.review_dimension)
            overlaps = bool(all(group) and group in groups)
            # Without a verified symbolic trace, keep business severity from being inverted by generic frequency weights.
            severity_offset = 0.0 if finding.scenario_trace_id else severity_bias.get(finding.severity, 0.0)
            return (not finding.critical, -(finding.priority or 0) + (0.12 if overlaps else 0) + severity_offset,
                    eligible_order[finding.decision_id])

        item = min(eligible, key=choice_key)
        eligible.remove(item)
        wording = normalized_question(item.question)
        if item.decision_id in seen_decisions or wording in used_wording:
            continue
        selected.append(item)
        seen_decisions.add(item.decision_id)
        used_wording.add(wording)
        groups.add((item.capability, item.review_dimension))
    return selected

