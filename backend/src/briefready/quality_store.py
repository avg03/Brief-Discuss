"""Versioned, conservative quality reports from authoritative records."""

from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from briefready.brief_store import current_atomic_statements, current_brief_contents
from briefready.brief_synthesis import document_fact_issues, document_matches
from briefready.contracts import EvidenceSpan, Requirement
from briefready.models import (
    AnswerRecord,
    BriefVersionRecord,
    DecisionRecord,
    EvidenceRecord,
    ProjectRecord,
    QualityRunRecord,
    RequirementRecord,
    SourceRecord,
)
from briefready.repository import ConflictError, NotFoundError
from briefready.semantic_validation import (
    PotentialConflict,
    SemanticInput,
    SemanticProposal,
    merge_semantic_review,
    validated_conflicts,
    semantic_batch,
)
from briefready.validation import QualitySummary, RequirementAudit, audit_requirement, summarize_quality
from briefready.question_service import unasked_primary_gaps
from briefready.decision_coverage import catalog_coverage
from briefready.dependency_graph import normalized_question
from briefready.secondary_store import outstanding_secondary


class QualityReport(BaseModel):
    audits: list[RequirementAudit]
    summary: QualitySummary
    document_audit_status: str = "pending"
    document_issues: list[str] = Field(default_factory=list)
    semantic_review_status: str = "unavailable"
    potential_conflicts: list[PotentialConflict] = Field(default_factory=list)
    finalization_allowed: bool = False


def semantic_inputs(session: Session, project_id: UUID) -> list[SemanticInput]:
    resolved_gaps = set(catalog_coverage(session, project_id).resolved_gap_ids)
    rows = list(session.scalars(
        select(RequirementRecord)
        .where(RequirementRecord.project_id == project_id, RequirementRecord.id.not_in(resolved_gaps))
        .order_by(RequirementRecord.created_at, RequirementRecord.id)
    ))
    items: list[SemanticInput] = []
    for row in rows:
        if (row.decision_coverage or {}).get("superseded"):
            continue
        if len(items) >= 40:
            break
        quotes = list(session.scalars(
            select(EvidenceRecord.quote)
            .where(
                EvidenceRecord.requirement_id == row.id,
                EvidenceRecord.requirement_version == row.version,
            )
            .order_by(EvidenceRecord.start_offset, EvidenceRecord.id)
        ))
        items.append(SemanticInput(
            requirement_id=row.id, text=row.text, status=row.status,
            evidence_quotes=quotes,
        ))
    return semantic_batch(items)


def build_quality_report(
    session: Session,
    project_id: UUID,
    *,
    semantic_proposal: SemanticProposal | None = None,
    semantic_review_status: str = "unavailable",
    document_result: tuple[str, list[str]] | None = None,
    outstanding: dict[str, str] | None = None,
) -> QualityReport:
    requirement_rows = list(
        session.scalars(
            select(RequirementRecord)
            .where(RequirementRecord.project_id == project_id)
            .order_by(RequirementRecord.created_at, RequirementRecord.id)
        )
    )
    coverage = catalog_coverage(session, project_id)
    resolved_gaps = set(coverage.resolved_gap_ids)
    requirement_rows = [row for row in requirement_rows if row.id not in resolved_gaps
                        and not (row.decision_coverage or {}).get("superseded")]
    evidence_texts: dict[UUID, str] = {}
    audits: list[RequirementAudit] = []
    blockers: list[str] = []
    project = session.get(ProjectRecord, project_id)
    if project and project.primary_dialogue is not None:
        if outstanding is None:
            from briefready.brief_store import project_brief_context

            outstanding = project_brief_context(session, project_id).pending
        blockers.extend("Outstanding project decision: " + value for value in outstanding.values())
    else:
        primary_gaps = unasked_primary_gaps(session, project_id)
        blockers.extend("Unasked project decision: " + question for question in primary_gaps)
        primary_keys = {normalized_question(prompt) for prompt in primary_gaps}
        if project:
            blockers.extend("Unasked implementation decision: " + prompt
                            for prompt in outstanding_secondary(session, project)
                            if normalized_question(prompt) not in primary_keys)
    for row in requirement_rows:
        span_rows = list(
            session.scalars(
                select(EvidenceRecord).where(
                    EvidenceRecord.requirement_id == row.id,
                    EvidenceRecord.requirement_version == row.version,
                )
            )
        )
        evidence: list[EvidenceSpan] = []
        for span in span_rows:
            origin_id = span.source_id or span.answer_id
            origin = session.get(SourceRecord, span.source_id) if span.source_id else session.get(AnswerRecord, span.answer_id)
            if origin_id and origin is not None and origin.project_id == project_id:
                evidence_texts[origin_id] = origin.raw_text
            evidence.append(
                EvidenceSpan(
                    source_id=span.source_id,
                    answer_id=span.answer_id,
                    start=span.start_offset,
                    end=span.end_offset,
                    quote=span.quote,
                    requirement_version=span.requirement_version,
                )
            )
        requirement = Requirement.model_validate({**row.__dict__, "evidence": evidence})
        audits.append(audit_requirement(requirement, evidence_texts))
        if row.status != "confirmed":
            blockers.append(f"Requirement {row.id} remains {row.status}: {row.text}")
    if outstanding is None:
        decisions = session.scalars(select(DecisionRecord).where(DecisionRecord.project_id == project_id))
        for decision in decisions:
            if decision.state != "answered" and decision.rule_id not in coverage.resolved:
                blockers.append(f"Decision {decision.id} remains {decision.state}: {decision.topic}")
    potential_conflicts: list[PotentialConflict] = []
    if semantic_proposal is not None:
        try:
            inputs = semantic_inputs(session, project_id)
            potential_conflicts = validated_conflicts(inputs, semantic_proposal)
            semantic_review_status = merge_semantic_review(
                audits, inputs, semantic_proposal
            )
            if len(requirement_rows) > len(inputs) and semantic_review_status == "complete":
                semantic_review_status = "partial"
        except ValueError:
            semantic_review_status = "invalid"
            potential_conflicts = []
    for conflict in potential_conflicts:
        blockers.append(
            f"Potential conflict between requirements {conflict.left_requirement_id} and "
            f"{conflict.right_requirement_id}: {conflict.reason}"
        )
    summary = summarize_quality(audits, blockers)
    latest = session.scalar(
        select(BriefVersionRecord)
        .where(BriefVersionRecord.project_id == project_id)
        .order_by(BriefVersionRecord.version.desc())
        .limit(1)
    )
    if document_result is not None:
        status, issues = document_result
    elif latest is None:
        status, issues = "missing", ["Generate a brief before document audit"]
    elif latest.origin != "generated":
        status, issues = "manual_edit_unreviewed", ["Reconcile manual edits through structured requirements and regenerate"]
    else:
        try:
            expected_content, expected_incomplete = current_brief_contents(session, project_id)
        except ConflictError as exc:
            status, issues = "failed", [str(exc)]
        else:
            issues = []
            if not document_matches(latest.content_markdown, expected_content):
                issues.append("Brief differs from current authoritative requirements or decisions")
            issues.extend(document_fact_issues(
                latest.content_markdown, current_atomic_statements(session, project_id), set(coverage.resolved),
            ))
            if latest.incomplete != expected_incomplete and not (
                latest.review_status == "finalized_draft" and latest.incomplete
            ):
                issues.append("Brief completeness label differs from current unresolved state")
            status = "passed" if not issues else "failed"
    return QualityReport(
        audits=audits,
        summary=summary,
        document_audit_status=status,
        document_issues=issues,
        semantic_review_status=semantic_review_status,
        potential_conflicts=potential_conflicts,
        finalization_allowed=status == "passed" and latest is not None and latest.review_status == "reviewed_draft",
    )


def save_quality_report(
    session: Session,
    project_id: UUID,
    *,
    expected_project_version: int,
    semantic_proposal: SemanticProposal | None = None,
    semantic_review_status: str = "unavailable",
) -> QualityRunRecord:
    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
    from briefready.workflow_execution import assert_stage_lease

    assert_stage_lease(session, project_id)
    if project is None:
        raise NotFoundError("Project not found")
    if project.version != expected_project_version:
        raise ConflictError("Project version changed; refresh before validation")
    existing = session.scalar(
        select(QualityRunRecord).where(
            QualityRunRecord.project_id == project_id,
            QualityRunRecord.project_version == project.version,
        )
    )
    if existing is not None:
        return existing
    report = build_quality_report(
        session, project_id,
        semantic_proposal=semantic_proposal,
        semantic_review_status=semantic_review_status,
    )
    run = QualityRunRecord(
        project_id=project_id,
        project_version=project.version,
        result_json=report.model_dump(mode="json"),
    )
    session.add(run)
    session.flush()
    return run

