"""Conservative nine-characteristic requirement quality baseline."""

import re
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, Field

from briefready.contracts import Requirement, RequirementStatus, ValidationOutcome


class Characteristic(StrEnum):
    NECESSARY = "necessary"
    APPROPRIATE = "appropriate"
    UNAMBIGUOUS = "unambiguous"
    COMPLETE = "complete"
    SINGULAR = "singular"
    FEASIBLE = "feasible"
    VERIFIABLE = "verifiable"
    CORRECT = "correct"
    CONFORMING = "conforming"


class CriterionResult(BaseModel):
    characteristic: Characteristic
    outcome: ValidationOutcome
    reason: str


class RequirementAudit(BaseModel):
    requirement_id: UUID
    criteria: list[CriterionResult]


class QualitySummary(BaseModel):
    assessed_pass_fraction: float | None = None
    unknown_count: int = Field(ge=0)
    unresolved_count: int = Field(ge=0)
    blockers: list[str]
    method: str = "Pass fraction excludes Unknown and Not Applicable; readiness is reported separately."


_VAGUE = re.compile(r"\b(fast|modern|nice|easy|user[- ]friendly|secure|seamless|best)\b", re.IGNORECASE)


def _evidence_matches(requirement: Requirement, evidence_texts: dict[UUID, str]) -> bool:
    if not requirement.evidence:
        return False
    for span in requirement.evidence:
        origin_id = span.source_id or span.answer_id
        text = evidence_texts.get(origin_id) if origin_id is not None else None
        if text is None or span.end > len(text) or text[span.start:span.end] != span.quote:
            return False
    return True


def audit_requirement(requirement: Requirement, evidence_texts: dict[UUID, str]) -> RequirementAudit:
    matched = _evidence_matches(requirement, evidence_texts)
    vague = bool(_VAGUE.search(requirement.text))
    results: list[CriterionResult] = []
    for characteristic in Characteristic:
        outcome = ValidationOutcome.UNKNOWN
        reason = "Requires semantic context or human review."
        if characteristic == Characteristic.UNAMBIGUOUS and vague:
            outcome = ValidationOutcome.FAIL
            reason = "Contains a subjective term that needs clarification."
        elif characteristic == Characteristic.VERIFIABLE and vague:
            outcome = ValidationOutcome.FAIL
            reason = "No measurable condition is present for the subjective term."
        elif characteristic == Characteristic.CONFORMING:
            if requirement.status == RequirementStatus.CONFIRMED:
                outcome = ValidationOutcome.PASS if matched else ValidationOutcome.FAIL
                reason = "Confirmed evidence spans match stored text." if matched else "Confirmed evidence is absent or mismatched."
            else:
                outcome = ValidationOutcome.NOT_APPLICABLE
                reason = "Unresolved candidate is not presented as confirmed scope."
        elif characteristic == Characteristic.FEASIBLE:
            reason = "No implementation, budget, schedule, or external feasibility evidence was assessed."
        elif characteristic == Characteristic.COMPLETE and requirement.status != RequirementStatus.CONFIRMED:
            outcome = ValidationOutcome.FAIL
            reason = "This item remains unclear or missing."
        results.append(CriterionResult(characteristic=characteristic, outcome=outcome, reason=reason))
    return RequirementAudit(requirement_id=requirement.id, criteria=results)


def summarize_quality(audits: list[RequirementAudit], unresolved: list[str]) -> QualitySummary:
    outcomes = [criterion.outcome for audit in audits for criterion in audit.criteria]
    assessed = [value for value in outcomes if value in {ValidationOutcome.PASS, ValidationOutcome.FAIL}]
    fraction = sum(value == ValidationOutcome.PASS for value in assessed) / len(assessed) if assessed else None
    return QualitySummary(
        assessed_pass_fraction=fraction,
        unknown_count=sum(value == ValidationOutcome.UNKNOWN for value in outcomes),
        unresolved_count=len(unresolved),
        blockers=unresolved,
    )

