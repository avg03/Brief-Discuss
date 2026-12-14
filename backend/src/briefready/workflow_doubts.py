"""Authoritative clarification handoff for evidence-linked workflow doubts."""

from hashlib import sha256
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from briefready.models import DecisionRecord, EvidenceRecord, ProjectRecord, QuestionRecord, RequirementRecord, SimulationRunRecord, WorkflowDoubtRecord

if TYPE_CHECKING:
    from briefready.contracts import ConversationDoubtProof
    from briefready.simulation import SimulationResult


def shown_review_decisions(project: ProjectRecord) -> set[str]:
    from briefready.config import intelligence_upgrade_enabled

    if not intelligence_upgrade_enabled():
        return set()
    return {item["decision_id"] for item in (project.primary_dialogue or {}).get("review_doubts", [])
            if item.get("shown") and item.get("decision_id")}


def publish_workflow_doubts(session: Session, run: SimulationRunRecord, result: "SimulationResult", *,
                            clarification_open: bool, evidence_by_requirement: dict[UUID, set[UUID]]) -> None:
    """Replace the project's pending projection under the simulation writer's project lock."""
    existing = {row.decision_id: row for row in session.scalars(select(WorkflowDoubtRecord).where(
        WorkflowDoubtRecord.project_id == run.project_id,
    ))}
    traces = {trace.scenario_id: workflow.fingerprint for workflow in result.workflow_scenarios.workflows.values()
              for trace in workflow.traces if trace.outcome == "missing_policy"} if result.workflow_scenarios and clarification_open else {}
    quality_open = clarification_open and any(finding.source == "incremental_quality" for finding in result.findings)
    handled = set(session.scalars(select(DecisionRecord.rule_id).where(DecisionRecord.project_id == run.project_id))) if traces or quality_open else set()
    current_evidence = set().union(*evidence_by_requirement.values())
    published = set()
    for finding in result.findings:
        fingerprint = traces.get(finding.scenario_trace_id)
        evidence = set(finding.evidence_ids)
        quality = quality_open and finding.source == "incremental_quality"
        if quality:
            fingerprint = sha256(f"{finding.decision_id}:{sorted(map(str, evidence))}".encode()).hexdigest()
        if (not fingerprint or not evidence <= current_evidence
                or not evidence.intersection(evidence_by_requirement.get(finding.triggering_requirement_id, set()))
                or finding.blocked_by or finding.deferred
                or finding.owner not in {"client", "joint"} or finding.decision_id in handled
                or finding.decision_id in published):
            continue
        data = dict(simulation_id=run.id, source_revision=run.project_version, scenario_trace_id=finding.scenario_trace_id,
                    dependency_fingerprint=fingerprint, evidence_ids=sorted(str(key) for key in evidence),
                    state="pending", context={"origin": "incremental_quality"} if quality else None)
        doubt = existing.get(finding.decision_id)
        if doubt is None:
            session.add(WorkflowDoubtRecord(project_id=run.project_id, decision_id=finding.decision_id, **data))
        elif doubt.state in {"pending", "stale"}:
            for key, value in data.items():
                setattr(doubt, key, value)
        published.add(finding.decision_id)
    for key, doubt in existing.items():
        if key not in published and doubt.state == "pending":
            doubt.state = "stale"


def claim_workflow_doubts(session: Session, run: SimulationRunRecord, questions: list[tuple[QuestionRecord, str]]) -> None:
    if not questions:
        return
    by_decision = {decision: question for question, decision in questions}
    for doubt in session.scalars(select(WorkflowDoubtRecord).where(
        WorkflowDoubtRecord.project_id == run.project_id, WorkflowDoubtRecord.simulation_id == run.id,
        WorkflowDoubtRecord.state == "pending", WorkflowDoubtRecord.decision_id.in_(by_decision),
    )):
        question = by_decision[doubt.decision_id]
        doubt.state = "claimed"
        doubt.question_id = question.id
        question.planning_metadata = {**question.planning_metadata, "workflow_doubt_id": str(doubt.id)}


def synchronize_workflow_doubts(session: Session, project_id: UUID, *, invalidate_pending: bool = False) -> None:
    """Close answered/deferred claims and retire pending rows after material changes."""
    if invalidate_pending:
        session.execute(update(WorkflowDoubtRecord).where(
            WorkflowDoubtRecord.project_id == project_id, WorkflowDoubtRecord.state == "pending",
        ).values(state="stale"))
    claims = session.execute(select(WorkflowDoubtRecord, QuestionRecord.state).join(
        QuestionRecord, QuestionRecord.id == WorkflowDoubtRecord.question_id,
    ).where(WorkflowDoubtRecord.project_id == project_id, WorkflowDoubtRecord.state == "claimed",
            QuestionRecord.project_id == project_id, QuestionRecord.state.in_(("answered", "deferred"))))
    for doubt, state in claims:
        doubt.state = "resolved" if state == "answered" else "deferred"


def conversation_doubt_for_question(session: Session, project: ProjectRecord, question: QuestionRecord) -> WorkflowDoubtRecord:
    """Validate an already issued doubt under the caller's project lock."""
    from briefready.decision_coverage import catalog_coverage
    from briefready.repository import ConflictError
    from briefready.scope_dependencies import affected_scope, capability_dependencies
    from briefready.scope_events import scope_events_after

    if question.project_id != project.id or question.phase != "secondary" or question.state != "open" or project.secondary_stopped:
        raise ConflictError("The freelancer question is no longer available in conversation")
    first = session.scalar(select(QuestionRecord.id).where(QuestionRecord.project_id == project.id,
        QuestionRecord.state == "open").order_by(QuestionRecord.created_at, QuestionRecord.id).limit(1))
    doubt = session.scalar(select(WorkflowDoubtRecord).where(WorkflowDoubtRecord.project_id == project.id,
        WorkflowDoubtRecord.question_id == question.id, WorkflowDoubtRecord.state == "claimed"))
    if first != question.id or doubt is None or question.planning_metadata.get("workflow_doubt_id") != str(doubt.id):
        raise ConflictError("The freelancer question is no longer available in conversation")
    events = scope_events_after(session, project.id, doubt.source_revision)
    index = capability_dependencies() if events else None
    doubt_keys = {f"decision:{doubt.decision_id}", f"scenario:{doubt.scenario_trace_id}"}
    scope_changed = len(events) == 100 or (index is not None and any(
        doubt_keys.intersection(affected_scope(event, index)) for event in events
    ))
    expected_evidence = {UUID(key) for key in doubt.evidence_ids}
    current_evidence = set(session.scalars(select(EvidenceRecord.id).join(RequirementRecord).where(
        EvidenceRecord.id.in_(expected_evidence), RequirementRecord.project_id == project.id,
        RequirementRecord.status == "confirmed", RequirementRecord.version == EvidenceRecord.requirement_version,
    )))
    decision = session.get(DecisionRecord, question.decision_id)
    if (scope_changed or not expected_evidence or current_evidence != expected_evidence
            or decision is None or decision.project_id != project.id or decision.state != "open"
            or decision.rule_id != doubt.decision_id or doubt.decision_id in catalog_coverage(session, project.id).resolved):
        raise ConflictError("The freelancer question changed. Continue in the project workspace.")
    return doubt


def validate_conversation_doubt_answer(session: Session, project: ProjectRecord, question: QuestionRecord,
                                       proof: "ConversationDoubtProof") -> None:
    from briefready.repository import ConflictError

    doubt = conversation_doubt_for_question(session, project, question)
    if doubt.id != proof.doubt_id or question.planning_metadata.get("conversation_presentation") != {
        "session_id": str(proof.session_id), "revision": project.version,
    }:
        raise ConflictError("Refresh the conversation question before saving its answer")
