"""The shared transaction boundary for changes to the project's evidence-backed scope."""

from collections.abc import Iterable
from functools import lru_cache
from uuid import UUID

from sqlalchemy import select, tuple_
from sqlalchemy.orm import Session

from briefready.capabilities import derive_capabilities
from briefready.dependency_graph import load_dependency_graph
from briefready.models import DecisionRecord, EvidenceRecord, ProjectRecord, QuestionRecord, RequirementRecord, ScopeEventRecord
from briefready.workflow_doubts import synchronize_workflow_doubts


@lru_cache(maxsize=1)
def _capability_ids() -> frozenset[str]:
    return frozenset(node.id for node in load_dependency_graph().nodes if node.kind == "capability")


def requirement_keys(requirement: RequirementRecord) -> set[str]:
    metadata = requirement.decision_coverage or {}
    if metadata.get("superseded") or metadata.get("private_profile"):
        return set()
    decisions = set(metadata.get("links", {}))
    decisions.update(proof["decision_id"] for proof in metadata.get("reviewed_aspects", []))
    keys = {f"decision:{key.removeprefix('decision:')}" for key in decisions}
    capabilities = {key.removeprefix("exclude:") for key in metadata.get("reviewed_capabilities", [])}
    if not metadata.get("review_pending"):
        capabilities.update(key.removeprefix("exclude:") for key in derive_capabilities([requirement]))
    keys.update(f"capability:{key}" for key in capabilities & _capability_ids())
    exclusion = metadata.get("excluded_capability")
    if exclusion:
        keys.add(f"capability:{exclusion}")
    return keys


def record_scope_change(
    session: Session,
    project: ProjectRecord,
    operation: str,
    requirements: Iterable[RequirementRecord] = (),
    *,
    decisions: Iterable[str] = (),
    previous_keys: Iterable[str] = (),
    origin_ids: Iterable[UUID] = (),
    retired_capabilities: Iterable[str] = (),
) -> ScopeEventRecord:
    """Advance a locked project and append its event in the caller's transaction."""
    rows = tuple(requirements)
    if any(row.project_id != project.id for row in rows):
        raise ValueError("Scope event contains a requirement from another project")
    session.flush()
    versions = {row.id: row.version for row in rows}
    before = set(previous_keys)
    after = {f"decision:{key.removeprefix('decision:')}" for key in decisions if key}
    after.update(key for row in rows for key in requirement_keys(row))
    evidence_ids: list[str] = []
    if versions:
        evidence_ids = sorted(str(key) for key in session.scalars(select(EvidenceRecord.id).where(
            tuple_(EvidenceRecord.requirement_id, EvidenceRecord.requirement_version).in_(list(versions.items())),
        )))
    project.version += 1
    event = ScopeEventRecord(project_id=project.id, revision=project.version, operation=operation, changes={
        "requirement_versions": {str(key): version for key, version in versions.items()},
        "old_keys": sorted(before),
        "new_keys": sorted(after),
        "evidence_ids": evidence_ids,
        "origin_ids": sorted({str(key) for key in origin_ids}),
    })
    session.add(event)
    if project.living_revision is not None:
        _retire_stale_living_questions(session, project.id, set(retired_capabilities))
    synchronize_workflow_doubts(session, project.id, invalidate_pending=True)
    return event


def _retire_stale_living_questions(session: Session, project_id: UUID, retired: set[str]) -> None:
    questions = [row for row in session.scalars(select(QuestionRecord).where(
        QuestionRecord.project_id == project_id, QuestionRecord.phase == "secondary", QuestionRecord.state == "open",
    )) if row.planning_metadata.get("living_proposal_id")]
    evidence_by_question = {row.id: {UUID(key) for key in row.planning_metadata.get("evidence_ids", [])} for row in questions}
    if not evidence_by_question:
        return
    current = set(session.scalars(select(EvidenceRecord.id).join(RequirementRecord).where(
        EvidenceRecord.id.in_(set().union(*evidence_by_question.values())), RequirementRecord.project_id == project_id,
        RequirementRecord.status == "confirmed", RequirementRecord.version == EvidenceRecord.requirement_version,
    )))
    for question in questions:
        if evidence_by_question[question.id] <= current and question.planning_metadata.get("capability") not in retired:
            continue
        question.state = "deferred"
        question.planning_metadata = {**question.planning_metadata, "living_evidence_superseded": True}
        decision = session.get(DecisionRecord, question.decision_id)
        if decision is not None and decision.project_id == project_id and decision.state == "open":
            decision.state = "deferred"
            decision.version += 1


def scope_events_after(session: Session, project_id: UUID, revision: int, *, limit: int = 100) -> list[ScopeEventRecord]:
    return list(session.scalars(select(ScopeEventRecord).where(
        ScopeEventRecord.project_id == project_id, ScopeEventRecord.revision > revision,
    ).order_by(ScopeEventRecord.revision).limit(min(max(limit, 1), 100))))
