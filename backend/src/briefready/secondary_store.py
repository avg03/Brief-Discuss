"""Persist bounded secondary questions from current-scope findings."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from briefready.models import DecisionRecord, ProjectRecord, QuestionRecord, SimulationRunRecord
from briefready.repository import ConflictError, NotFoundError, add_question
from briefready.question_forms import text_form
from briefready.secondary import SecondaryPolicy, SecondaryProgress, next_secondary_questions
from briefready.simulation import SimulationResult
from briefready.simulation_store import current_findings, scope_fingerprint
from briefready.decision_coverage import catalog_coverage


def schedule_secondary(
    session: Session,
    project_id: UUID,
    *,
    expected_project_version: int,
    policy: SecondaryPolicy | None = None,
) -> list[QuestionRecord]:
    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
    if project is None:
        raise NotFoundError("Project not found")
    if project.version != expected_project_version:
        raise ConflictError("Project version changed; refresh before scheduling")
    run = session.scalar(
        select(SimulationRunRecord)
        .where(SimulationRunRecord.project_id == project_id)
        .order_by(SimulationRunRecord.created_at.desc(), SimulationRunRecord.id.desc())
        .limit(1)
    )
    if run is None:
        raise ConflictError("Run freelancer review before secondary questions")
    if run.scope_fingerprint != scope_fingerprint(session, project_id):
        raise ConflictError("Freelancer findings are stale; rerun the review")
    prior_decisions = list(session.scalars(select(DecisionRecord).where(DecisionRecord.project_id == project_id)))
    if any(row.state == "open" for row in prior_decisions):
        raise ConflictError("Resolve or defer open questions before secondary planning")
    handled_ids = {row.rule_id for row in prior_decisions if row.rule_id}
    handled_ids.update(catalog_coverage(session, project_id).resolved)
    progress = SecondaryProgress(
        rounds_used=project.secondary_rounds_used,
        questions_asked=project.secondary_questions_asked,
        stopped=project.secondary_stopped,
        resolved=handled_ids,
    )
    result = SimulationResult.model_validate(run.result_json)
    selected = next_secondary_questions(result.findings, progress, policy or SecondaryPolicy())
    created = [
        add_question(
            session,
            project_id,
            finding.missing_decision or finding.question,
            finding.question,
            owner=finding.owner,
            phase="secondary",
            rule_id=finding.decision_id,
            form=text_form(help_text=finding.rationale[:700]),
        )
        for finding in selected
    ]
    for question, finding in zip(created, selected, strict=True):
        question.planning_metadata = {
            "simulation_id": str(run.id), "engine_version": result.engine_version,
            "priority": finding.priority, "critical": finding.critical, "origin": finding.origin,
            "triggering_requirement_id": str(finding.triggering_requirement_id),
        }
    if created:
        project.secondary_rounds_used += 1
        project.secondary_questions_asked += len(created)
        project.status = "clarifying_secondary"
        project.version += 1
        session.flush()
    return created


def outstanding_secondary(session: Session, project: ProjectRecord) -> list[str]:
    """Carry unasked, currently applicable findings into the reviewed brief."""
    findings = current_findings(session, project.id)
    if not findings:
        return []
    handled = set(session.scalars(select(DecisionRecord.rule_id).where(
        DecisionRecord.project_id == project.id, DecisionRecord.rule_id.is_not(None),
    ))) | set(catalog_coverage(session, project.id).resolved)
    progress = SecondaryProgress(rounds_used=project.secondary_rounds_used,
                                 questions_asked=project.secondary_questions_asked,
                                 stopped=project.secondary_stopped, resolved=handled)
    if next_secondary_questions(findings, progress):
        return []
    return [finding.question for finding in findings
            if finding.owner in {"client", "joint"} and not finding.deferred
            and not finding.blocked_by and finding.decision_id not in handled]


def stop_secondary(
    session: Session,
    project_id: UUID,
    *,
    expected_project_version: int,
) -> ProjectRecord:
    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
    if project is None:
        raise NotFoundError("Project not found")
    if project.secondary_stopped:
        return project
    if project.version != expected_project_version:
        raise ConflictError("Project version changed; refresh before stopping")
    if not project.secondary_stopped:
        open_questions = session.scalars(select(QuestionRecord).where(
            QuestionRecord.project_id == project_id,
            QuestionRecord.phase == "secondary",
            QuestionRecord.state == "open",
        ))
        for question in open_questions:
            decision = session.get(DecisionRecord, question.decision_id)
            if decision is None or decision.project_id != project_id:
                raise ConflictError("Secondary question decision is missing")
            question.state = "deferred"
            decision.state = "deferred"
            decision.version += 1
        project.secondary_stopped = True
        project.status = "review"
        project.version += 1
        session.flush()
    return project

