"""Recommend the next backend action from authoritative project records."""

from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from briefready.brief_store import bound_audit, brief_validation_status, current_brief_contents
from briefready.brief_synthesis import document_matches
from briefready.models import (
    BriefVersionRecord,
    DecisionRecord,
    ProjectRecord,
    QualityRunRecord,
    QuestionRecord,
    RequirementRecord,
    SimulationRunRecord,
)
from briefready.question_service import explain_primary_questions
from briefready.repository import ConflictError, NotFoundError
from briefready.secondary import SecondaryPolicy, SecondaryProgress, next_secondary_questions
from briefready.simulation import SimulationResult
from briefready.simulation_store import confirmed_features, scope_fingerprint
from briefready.decision_coverage import catalog_coverage
from briefready.project_context import ProjectContext, load_project_context
from briefready.config import intelligence_upgrade_enabled
from briefready.workflow_doubts import shown_review_decisions
from briefready.recommendations import RecommendationOffer, offers


class WorkflowStatus(BaseModel):
    project_id: UUID
    project_version: int
    next_action: str
    open_question_ids: list[UUID] = Field(default_factory=list)
    unresolved_count: int = 0
    notes: list[str] = Field(default_factory=list)
    client_details_ready_to_ask: bool = False
    scope_refinement_available: bool = False
    intelligence_upgrade: bool = False
    recommendations: list[RecommendationOffer] = Field(default_factory=list)


def workflow_status(session: Session, project_id: UUID, *, projection: ProjectContext | None = None) -> WorkflowStatus:
    data = projection or load_project_context(session, project_id)
    project = data.project
    decisions, requirements = data.decisions, data.requirements
    open_questions = [row for row in data.questions if row.state == "open"]
    coverage = catalog_coverage(session, project_id, projection=data)
    resolved_gaps = set(coverage.resolved_gap_ids)
    unresolved = sum(row.status != "confirmed" and row.id not in resolved_gaps
                     and not (row.decision_coverage or {}).get("superseded") for row in requirements) + sum(
        row.state != "answered" for row in decisions
    )
    dialogue = project.primary_dialogue
    primary_plan = explain_primary_questions(session, project_id, expected_project_version=project.version,
                                             mode="initial", projection=data, coverage=coverage
                                             ) if requirements or dialogue is not None else None
    if primary_plan:
        unresolved += sum(row.eligibility in {"eligible", "prerequisite_pending", "below_threshold", "question_budget_reached"}
                          for row in primary_plan.candidates)
    base = dict(
        project_id=project_id,
        project_version=project.version,
        open_question_ids=[row.id for row in open_questions],
        unresolved_count=unresolved,
        intelligence_upgrade=intelligence_upgrade_enabled(),
    )
    if open_questions:
        primary_open = any(row.phase == "primary" for row in open_questions)
        phase = "secondary" if not primary_open and any(row.phase == "secondary" for row in open_questions) else "primary"
        return WorkflowStatus(**base, next_action=f"answer_{phase}")
    if dialogue is not None and not dialogue.get("compilation"):
        if not dialogue["messages"]:
            return WorkflowStatus(**base, next_action="extract")
        if primary_plan.selected:
            return WorkflowStatus(**base, next_action="plan_primary")
        return WorkflowStatus(**base, next_action="compile_primary")
    if not requirements:
        return WorkflowStatus(**base, next_action="extract")

    latest_brief = session.scalar(
        select(BriefVersionRecord).where(BriefVersionRecord.project_id == project_id)
        .order_by(BriefVersionRecord.version.desc()).limit(1)
    )
    if dialogue is None and latest_brief is None and primary_plan and primary_plan.selected:
        return WorkflowStatus(**base, next_action="plan_primary")
    pre_change_brief = bool(latest_brief is not None and project.living_revision is not None
                            and latest_brief.source_project_version < project.living_revision)
    if latest_brief is not None and latest_brief.origin == "owner_edit" and not pre_change_brief:
        return WorkflowStatus(
            **base, next_action="reconcile_manual_edit",
            notes=["Review structured requirements and regenerate before approving this manual draft"],
        )
    audit = bound_audit(session, latest_brief) if latest_brief is not None else None
    if audit is not None:
        validation = brief_validation_status(session, latest_brief, projection=data, coverage=coverage, report=audit)
        if validation != "stale":
            if validation == "validated" and latest_brief.review_status == "finalized_draft":
                return WorkflowStatus(**base, next_action="complete")
            if validation == "validated" and latest_brief.review_status == "reviewed_draft":
                return WorkflowStatus(**base, next_action="finalize_draft")
            for mode, flag in (("details", "client_details_ready_to_ask"), ("refine", "scope_refinement_available")):
                base[flag] = bool(explain_primary_questions(
                    session, project_id, expected_project_version=project.version, mode=mode,
                    projection=data, coverage=coverage).selected)
            failed_compilation = dialogue is not None and dialogue["compilation"]["status"] == "failed"
            reliability = audit.result_json.get("reliability", {})
            notes = (["Conversation review could not account for every answer. An incomplete draft is available."]
                     if failed_compilation else reliability.get("publication_blockers")
                     or (["Your draft is ready, but final verification could not be completed."]
                         if reliability.get("verification_retry_available") else ["Review the draft before sharing."]))
            return WorkflowStatus(**base, next_action="review_brief", notes=notes if validation == "unvalidated_draft" else [])
    try:
        if latest_brief is None:
            confirmed = confirmed_features(session, project_id, projection=data)
            needs_brief = True
        else:
            expected_content, expected_incomplete = current_brief_contents(session, project_id, projection=data)
            matches = document_matches(latest_brief.content_markdown, expected_content)
            if matches and latest_brief.review_status == "finalized_draft" and not pre_change_brief:
                return WorkflowStatus(**base, next_action="review_brief",
                                      notes=["This historical brief has no current independent document audit."])
            needs_brief = (pre_change_brief or audit is not None or not matches
                           or latest_brief.incomplete != expected_incomplete)
    except ConflictError as exc:
        return WorkflowStatus(**base, next_action="review_requirements", notes=[str(exc)])
    eligible_scope_ids = {row.id for row in requirements if row.status == "confirmed"
                          and (not (row.decision_coverage or {}).get("conditional")
                               or (row.decision_coverage or {}).get("kind") in {"requirement", "policy", "constraint"})}
    if (latest_brief is None and any(not feature.private_profile and feature.requirement_id in eligible_scope_ids
                                    for feature in confirmed)) or (
        latest_brief is not None and eligible_scope_ids
    ):
        simulation = session.scalar(
            select(SimulationRunRecord)
            .where(SimulationRunRecord.project_id == project_id)
            .order_by(SimulationRunRecord.created_at.desc(), SimulationRunRecord.id.desc())
            .limit(1)
        )
        if simulation is None or simulation.scope_fingerprint != scope_fingerprint(session, project_id, projection=data):
            return WorkflowStatus(**base, next_action="run_simulation")
        if not project.secondary_stopped and project.living_revision is None:
            progress = SecondaryProgress(
                rounds_used=project.secondary_rounds_used,
                questions_asked=project.secondary_questions_asked,
                stopped=project.secondary_stopped,
                resolved={row.rule_id for row in decisions if row.rule_id}
                    | set(coverage.resolved) | shown_review_decisions(project),
            )
            findings = SimulationResult.model_validate(simulation.result_json).findings
            if next_secondary_questions(findings, progress, SecondaryPolicy()):
                return WorkflowStatus(**base, next_action="plan_secondary")

    if needs_brief or latest_brief is None:
        if intelligence_upgrade_enabled() and latest_brief is None and eligible_scope_ids:
            from briefready.incremental_quality import run_incremental_quality

            run_incremental_quality(
                session, project_id, checkpoint="before_recommendations",
                projection=data, coverage=coverage, persist_doubts=False,
            )
            suggestions = offers(session, project_id, data)
            if suggestions:
                return WorkflowStatus(**base, next_action="review_recommendations", recommendations=suggestions)
        return WorkflowStatus(**base, next_action="generate_brief", notes=(
            ["Freelancer review was skipped because conversation review failed."]
            if dialogue is not None and dialogue["compilation"]["status"] == "failed" else
            ["No confirmed scope was available for freelancer review."] if not eligible_scope_ids else []))
    quality = session.scalar(select(QualityRunRecord).where(
        QualityRunRecord.project_id == project_id,
        QualityRunRecord.project_version == project.version,
    ))
    if quality is None:
        return WorkflowStatus(**base, next_action="run_quality")
    if quality.result_json.get("document_audit_status") != "passed":
        return WorkflowStatus(**base, next_action="generate_brief",
            notes=list(quality.result_json.get("document_issues", [])))
    if latest_brief.review_status == "unreviewed":
        for mode, flag in (("details", "client_details_ready_to_ask"), ("refine", "scope_refinement_available")):
            base[flag] = bool(explain_primary_questions(session, project_id,
                              expected_project_version=project.version, mode=mode).selected)
        return WorkflowStatus(**base, next_action="review_brief")
    if latest_brief.review_status == "reviewed_draft":
        return WorkflowStatus(**base, next_action="finalize_draft")
    return WorkflowStatus(**base, next_action="complete")
