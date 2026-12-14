"""Owner-authenticated virtual-freelancer review."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from briefready.api.common import engine, hidden_access_error, owner_token
from briefready.db import session_scope
from briefready.decision_coverage import catalog_coverage
from briefready.models import EvidenceRecord, ProjectRecord, QuestionRecord, RequirementRecord, SimulationRunRecord
from briefready.project_context import ProjectContext, load_project_context
from briefready.repository import ConflictError, NotFoundError
from briefready.security import ProjectAccessDenied, require_project_owner
from briefready.review_service import run_freelancer_review
from briefready.simulation import SimulationResult
from briefready.simulation_store import scope_fingerprint

router = APIRouter(prefix="/api/projects/{project_id}/simulation", tags=["simulation"])


class SimulateRequest(BaseModel):
    expected_project_version: int = Field(ge=1)


class SimulationQuote(BaseModel):
    requirement_id: UUID
    requirement_version: int
    quote: str
    current: bool


class FindingDisposition(BaseModel):
    status: Literal["resolved", "question_open", "deferred", "blocked", "unresolved"]
    question_id: UUID | None = None


class ResolvedFollowup(BaseModel):
    decision_id: str
    question_id: UUID
    question: str


class SimulationResponse(BaseModel):
    id: UUID
    project_version: int
    stale: bool
    result: SimulationResult
    evidence: dict[UUID, SimulationQuote] = Field(default_factory=dict)
    finding_dispositions: dict[str, FindingDisposition] = Field(default_factory=dict)
    resolved_followups: list[ResolvedFollowup] = Field(default_factory=list)


def _review_evidence(session: Session, data: ProjectContext, result: SimulationResult) -> dict[UUID, SimulationQuote]:
    cited = {key for finding in result.findings for key in finding.evidence_ids}
    if result.workflow_consistency:
        cited.update(result.workflow_consistency.evidence_ids)
    if result.novel_workflow_review:
        cited.update(key for candidate in result.novel_workflow_review.candidates for key in candidate.evidence_ids)
    if review := result.workflow_scenarios:
        for workflow in review.workflows.values():
            cited.update(workflow.scope_evidence_ids)
            cited.update(key for trace in workflow.traces for key in trace.policy_evidence_ids)
        if resource := review.shared_resource:
            cited.update(resource.sharing_evidence_ids)
            cited.update(resource.capacity_evidence_ids)
    if not cited:
        return {}
    rows = session.execute(select(EvidenceRecord, RequirementRecord).join(
        RequirementRecord, RequirementRecord.id == EvidenceRecord.requirement_id,
    ).where(RequirementRecord.project_id == data.project.id, EvidenceRecord.id.in_(cited)))
    quotes = {}
    for span, requirement in rows:
        source = data.origin(span)
        if (source is None or source.project_id != data.project.id
                or not 0 <= span.start_offset < span.end_offset <= len(source.raw_text)
                or source.raw_text[span.start_offset:span.end_offset] != span.quote):
            continue
        quotes[span.id] = SimulationQuote(requirement_id=requirement.id, requirement_version=span.requirement_version,
            quote=span.quote, current=requirement.version == span.requirement_version and requirement.status == "confirmed"
            and not requirement.decision_coverage.get("superseded"))
    return quotes


def _response(session: Session, row: SimulationRunRecord) -> SimulationResponse:
    data = load_project_context(session, row.project_id)
    result = SimulationResult.model_validate(row.result_json)
    coverage = catalog_coverage(session, row.project_id, projection=data)
    questions: dict[str, QuestionRecord] = {}
    for question in reversed(data.questions):
        decision = data.decisions_by_id.get(question.decision_id)
        if decision and decision.rule_id and question.phase == "secondary":
            questions.setdefault(decision.rule_id, question)
    dispositions = {}
    for finding in result.findings:
        key = finding.decision_id
        question = questions.get(key)
        if key in coverage.resolved:
            status = "resolved"
        elif question and question.state == "open":
            status = "question_open"
        elif finding.deferred or question and question.state == "deferred":
            status = "deferred"
        else:
            status = "blocked" if finding.blocked_by else "unresolved"
        dispositions[key] = FindingDisposition(status=status, question_id=question.id if question else None)
    quotes = _review_evidence(session, data, result)
    fingerprint = scope_fingerprint(session, row.project_id, projection=data)
    if session.scalar(select(ProjectRecord.version).where(ProjectRecord.id == row.project_id)) != data.revision:
        raise ConflictError("Project changed while loading the review; refresh and retry")
    return SimulationResponse(
        id=row.id,
        project_version=row.project_version,
        stale=row.scope_fingerprint != fingerprint,
        result=result,
        evidence=quotes,
        finding_dispositions=dispositions,
        resolved_followups=[ResolvedFollowup(decision_id=key, question_id=question.id, question=question.prompt)
                            for key, question in questions.items() if key in coverage.resolved],
    )


@router.get("", response_model=SimulationResponse)
def get_simulation(project_id: UUID, authorization: str | None = Header(default=None, alias="X-Project-Token")) -> SimulationResponse:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            row = session.scalar(
                select(SimulationRunRecord)
                .where(SimulationRunRecord.project_id == project_id)
                .order_by(SimulationRunRecord.created_at.desc(), SimulationRunRecord.id.desc())
                .limit(1)
            )
            if row is None:
                raise HTTPException(status_code=404, detail="Simulation not run")
            return _response(session, row)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.post("", response_model=SimulationResponse)
def run_simulation(
    project_id: UUID,
    request: SimulateRequest,
    authorization: str | None = Header(default=None, alias="X-Project-Token"),
) -> SimulationResponse:
    """Review evidenced Confirmed scope, with a rule-based fallback."""
    token = owner_token(authorization)
    try:
        db = engine()
        with session_scope(db) as session:
            require_project_owner(session, project_id, token)
        saved = run_freelancer_review(db, project_id, request.expected_project_version)
        with session_scope(db) as session:
            return _response(session, saved)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc

