"""Persist bounded secondary questions from current-scope findings."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from briefready.capabilities import has_branch_evidence
from briefready.models import AnswerRecord, DecisionRecord, ProjectRecord, QuestionRecord, RequirementRecord, SimulationRunRecord
from briefready.primary_selection import business_context_profile
from briefready.repository import ConflictError, NotFoundError, add_question
from briefready.question_forms import text_form
from briefready.secondary import SecondaryPolicy, SecondaryProgress, next_secondary_questions
from briefready.simulation import Finding, SimulationResult
from briefready.simulation_store import current_findings, scope_fingerprint
from briefready.decision_coverage import catalog_coverage
from briefready.workflow_doubts import claim_workflow_doubts, shown_review_decisions, synchronize_workflow_doubts


def schedule_secondary(
    session: Session,
    project_id: UUID,
    *,
    expected_project_version: int,
    policy: SecondaryPolicy | None = None,
) -> list[QuestionRecord]:
    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
    from briefready.workflow_execution import assert_stage_lease

    assert_stage_lease(session, project_id)
    if project is None:
        raise NotFoundError("Project not found")
    if project.version != expected_project_version:
        raise ConflictError("Project version changed; refresh before scheduling")
    if project.living_revision is not None:
        return []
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
    handled_ids.update(shown_review_decisions(project))
    progress = SecondaryProgress(
        rounds_used=project.secondary_rounds_used,
        questions_asked=project.secondary_questions_asked,
        stopped=project.secondary_stopped,
        resolved=handled_ids,
    )
    result = SimulationResult.model_validate(run.result_json)
    profile = business_context_profile(project.primary_dialogue) if project.primary_dialogue is not None else {"mode": "unknown"}
    scope_texts = [
        row.text for row in session.scalars(select(RequirementRecord).where(
            RequirementRecord.project_id == project_id,
            RequirementRecord.status == "confirmed",
        ))
        if not (row.decision_coverage or {}).get("superseded")
    ]
    service_only = profile["mode"] == "service" and not any(
        has_branch_evidence(text, "fulfilment") for text in scope_texts
    )
    excluded_caps = set(result.excluded_capabilities)
    applicable_findings = [
        finding for finding in result.findings
        if finding.capability not in excluded_caps
        and not (service_only and finding.capability in {"fulfilment", "delivery", "shipping", "inventory", "cart"})
    ]
    policy = policy or SecondaryPolicy()
    selected = next_secondary_questions(applicable_findings, progress, policy)
    created = [_create_secondary_question(session, project_id, finding) for finding in selected]
    for question, finding in zip(created, selected, strict=True):
        question.planning_metadata = {**question.planning_metadata,
            "simulation_id": str(run.id), "engine_version": result.engine_version,
        }
        if finding.scenario_trace_id:
            question.planning_metadata = {**question.planning_metadata, "scenario_trace_id": finding.scenario_trace_id}
    if created:
        claim_workflow_doubts(session, run, [(question, finding.decision_id) for question, finding in
                              zip(created, selected, strict=True)
                              if finding.scenario_trace_id or finding.source == "incremental_quality"])
        project.secondary_rounds_used += 1
        project.secondary_questions_asked += len(created)
        project.status = "clarifying_secondary"
        project.version += 1
        if project.secondary_rounds_used >= policy.max_rounds or project.secondary_questions_asked >= policy.max_questions:
            synchronize_workflow_doubts(session, project_id, invalidate_pending=True)
        session.flush()
    return created


def _create_secondary_question(session: Session, project_id: UUID, finding: Finding,
                               decision: DecisionRecord | None = None) -> QuestionRecord:
    question = add_question(session, project_id, finding.missing_decision or finding.question, finding.question,
                            owner=finding.owner, phase="secondary", rule_id=finding.decision_id,
                            form=text_form(help_text=finding.rationale[:700]), existing_decision=decision)
    question.planning_metadata = {
        "priority": finding.priority, "critical": finding.critical, "origin": finding.origin,
        "triggering_requirement_id": str(finding.triggering_requirement_id),
    }
    return question


def schedule_living_followups(session: Session, project: ProjectRecord, proposal_id: UUID,
                              findings: list[Finding], reopenable: set[str], resolved: set[str]) -> list[QuestionRecord]:
    """Issue one reviewed group without consuming or resetting the initial round."""
    decisions = {row.rule_id: row for row in session.scalars(select(DecisionRecord).where(
        DecisionRecord.project_id == project.id, DecisionRecord.rule_id.is_not(None),
    ))}
    handled = set(decisions) - {key for key in reopenable
                                if key in decisions and decisions[key].state == "deferred"}
    selected = next_secondary_questions(findings, SecondaryProgress(rounds_used=0, questions_asked=0,
                                                                    resolved=handled | resolved))
    created = []
    for finding in selected:
        decision = decisions.get(finding.decision_id)
        if decision is not None:
            _reopen_decision(session, decision)
        question = _create_secondary_question(session, project.id, finding, decision)
        question.planning_metadata = {
            **question.planning_metadata, "living_proposal_id": str(proposal_id), "source_revision": project.version,
            "capability": finding.capability,
            "evidence_ids": sorted(str(item) for item in finding.evidence_ids),
        }
        created.append(question)
    return created


def _reopen_decision(session: Session, decision: DecisionRecord) -> None:
    previous = list(session.execute(select(QuestionRecord, AnswerRecord.raw_text).outerjoin(
        AnswerRecord, AnswerRecord.question_id == QuestionRecord.id,
    ).where(QuestionRecord.decision_id == decision.id, QuestionRecord.project_id == decision.project_id)
        .order_by(QuestionRecord.created_at.desc(), QuestionRecord.id.desc())))
    if any(question.state == "open" for question, _ in previous):
        raise ConflictError("A question for this decision is already open")
    for index, (question, answer) in enumerate(previous):
        if "historical_answer" not in question.planning_metadata:
            archived = answer if answer is not None else decision.answer if index == 0 else None
            question.planning_metadata = {**question.planning_metadata, "historical_answer": archived}
    decision.state = "open"
    decision.answer = None
    decision.version += 1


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
                                 stopped=project.secondary_stopped or project.living_revision is not None, resolved=handled)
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
    open_questions = list(session.scalars(select(QuestionRecord).where(
        QuestionRecord.project_id == project_id, QuestionRecord.phase == "secondary", QuestionRecord.state == "open",
    )))
    if project.secondary_stopped and not open_questions:
        return project
    if project.version != expected_project_version:
        raise ConflictError("Project version changed; refresh before stopping")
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
    synchronize_workflow_doubts(session, project_id, invalidate_pending=True)
    return project

