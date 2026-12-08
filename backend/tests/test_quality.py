from datetime import datetime, timezone
from uuid import uuid4

from briefready.contracts import EvidenceSpan, Requirement, RequirementOrigin, RequirementStatus, ValidationOutcome
from briefready.validation import Characteristic, audit_requirement, summarize_quality


def test_vague_speed_requirement_fails_ambiguity_and_verifiability() -> None:
    source_id = uuid4()
    text = "Website should be fast"
    requirement = Requirement(
        id=uuid4(),
        project_id=uuid4(),
        text=text,
        status=RequirementStatus.CONFIRMED,
        origin=RequirementOrigin.EXPLICIT,
        version=1,
        evidence=[EvidenceSpan(source_id=source_id, start=0, end=len(text), quote=text)],
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    audit = audit_requirement(requirement, {source_id: text})
    outcomes = {item.characteristic: item.outcome for item in audit.criteria}
    assert outcomes[Characteristic.UNAMBIGUOUS] == ValidationOutcome.FAIL
    assert outcomes[Characteristic.VERIFIABLE] == ValidationOutcome.FAIL
    assert outcomes[Characteristic.FEASIBLE] == ValidationOutcome.UNKNOWN
    summary = summarize_quality([audit], ["Payment method unresolved"])
    assert summary.unresolved_count == 1
    assert summary.blockers

