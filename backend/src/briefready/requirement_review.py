"""Versioned requirement corrections with explicit owner confirmation."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from briefready.contracts import RequirementStatus
from briefready.decision_coverage import refresh_recorded_decisions
from briefready.models import (
    EvidenceRecord,
    ProjectRecord,
    RequirementRecord,
    RequirementRevisionRecord,
)
from briefready.repository import ConflictError, NotFoundError, add_source
from briefready.scope_events import record_scope_change, requirement_keys


def revise_requirement(
    session: Session,
    project_id: UUID,
    requirement_id: UUID,
    *,
    new_text: str,
    new_status: RequirementStatus,
    expected_requirement_version: int,
    confirm_as_client: bool,
) -> RequirementRecord:
    if not new_text.strip():
        raise ValueError("Requirement text cannot be empty")
    if len(new_text) > 5000:
        raise ValueError("Requirement text is too long")
    if new_status == RequirementStatus.CONFIRMED and not confirm_as_client:
        raise ConflictError("Explicit client confirmation is required")

    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
    if project is None:
        raise NotFoundError("Project not found")
    requirement = session.scalar(
        select(RequirementRecord)
        .where(RequirementRecord.id == requirement_id, RequirementRecord.project_id == project_id)
        .with_for_update()
    )
    if requirement is None:
        raise NotFoundError("Requirement not found in project")
    if requirement.version != expected_requirement_version:
        raise ConflictError("Requirement version changed; refresh before editing")
    previous_keys = requirement_keys(requirement)
    metadata = requirement.decision_coverage or {}
    affected = set(metadata.get("links", {})) | {proof["decision_id"] for proof in metadata.get("reviewed_aspects", [])}
    evidence = None
    if new_status == RequirementStatus.CONFIRMED:
        statement = add_source(session, project_id, new_text, kind="client_review")
        evidence = EvidenceRecord(source_id=statement.id, start_offset=0, end_offset=len(new_text), quote=new_text)
    apply_requirement_revision(session, requirement, new_text, new_status, evidence)
    refresh_recorded_decisions(session, project_id, affected)
    record_scope_change(session, project, "requirement_revision", [requirement], previous_keys=previous_keys)
    session.flush()
    return requirement


def apply_requirement_revision(
    session: Session, requirement: RequirementRecord, new_text: str,
    new_status: RequirementStatus, evidence: EvidenceRecord | None,
) -> None:
    """Write a reviewed revision inside the caller's locked scope transaction."""
    requirement_id = requirement.id
    old_text, old_status, old_version = requirement.text, requirement.status, requirement.version
    new_version = old_version + 1
    if new_status == RequirementStatus.CONFIRMED:
        if evidence is None:
            raise ValueError("A confirmed revision requires client evidence")
        evidence.requirement_id = requirement_id
        evidence.requirement_version = new_version
        session.add(evidence)
    elif new_status == RequirementStatus.UNCLEAR and new_text == old_text:
        prior = session.scalars(
            select(EvidenceRecord).where(
                EvidenceRecord.requirement_id == requirement_id,
                EvidenceRecord.requirement_version == old_version,
            )
        )
        for span in prior:
            session.add(
                EvidenceRecord(
                    requirement_id=requirement_id,
                    requirement_version=new_version,
                    source_id=span.source_id,
                    answer_id=span.answer_id,
                    start_offset=span.start_offset,
                    end_offset=span.end_offset,
                    quote=span.quote,
                )
            )

    requirement.text = new_text
    requirement.status = new_status.value
    requirement.version = new_version
    requirement.decision_coverage = {}  # Old semantic mappings never survive a revision.
    requirement.support_note = "Explicit owner confirmation" if new_status == RequirementStatus.CONFIRMED else None
    session.add(
        RequirementRevisionRecord(
            requirement_id=requirement_id,
            from_version=old_version,
            to_version=new_version,
            old_text=old_text,
            new_text=new_text,
            old_status=old_status,
            new_status=new_status.value,
            editor="owner",
        )
    )

