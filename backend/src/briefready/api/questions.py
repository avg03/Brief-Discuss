"""Owner-authenticated primary question scheduling and deferral."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException
from psycopg import Error as PsycopgError
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from briefready.api.common import engine, hidden_access_error, owner_token
from briefready.checkpoint import postgres_workflow
from briefready.contracts import ConversationDoubtProof, SpokenAnswer
from briefready.db import session_scope
from briefready.models import AnswerRecord, DecisionRecord, QuestionRecord
from briefready.question_service import defer_question, plan_primary_questions, stop_primary
from briefready.question_service import PrimaryPlan, explain_primary_questions
from briefready.question_forms import QuestionFormSchema
from briefready.repository import ConflictError, NotFoundError
from briefready.security import ProjectAccessDenied, require_project_owner
from briefready.service import ProjectService
from briefready.workflow_metrics import measure_stage

router = APIRouter(prefix="/api/projects/{project_id}/questions", tags=["questions"])


class PlanQuestionsRequest(BaseModel):
    expected_project_version: int = Field(ge=1)
    mode: Literal["initial", "details", "refine"] = "initial"


class DeferQuestionRequest(BaseModel):
    expected_project_version: int = Field(ge=1)


class PendingAnswer(BaseModel):
    raw_text: str
    key: str
    voice: SpokenAnswer | None = None
    conversation_doubt: ConversationDoubtProof | None = None


class QuestionResponse(BaseModel):
    id: UUID
    decision_id: UUID
    rule_id: str | None
    prompt: str
    owner: str
    phase: str
    state: str
    form: QuestionFormSchema
    answer: str | None = None
    planning: dict = Field(default_factory=dict)
    pending_answer: PendingAnswer | None = None


def _response(session: Session, question: QuestionRecord, pending: AnswerRecord | None = None) -> QuestionResponse:
    decision = session.get(DecisionRecord, question.decision_id)
    if decision is None or decision.project_id != question.project_id:
        raise NotFoundError("Question decision not found in project")
    metadata = (pending.voice_metadata or {}) if pending else {}
    return QuestionResponse(
        id=question.id,
        decision_id=decision.id,
        rule_id=decision.rule_id,
        prompt=question.prompt,
        owner=decision.owner,
        phase=question.phase,
        state=question.state,
        form=QuestionFormSchema.model_validate(question.form_schema),
        answer=(question.planning_metadata or {}).get("historical_answer", decision.answer),
        planning=question.planning_metadata or {},
        pending_answer=PendingAnswer(raw_text=pending.raw_text, key=pending.idempotency_key,
            voice={key: metadata[key] for key in ("recognized_text", "session_id") if key in metadata} or None,
            conversation_doubt=metadata.get("conversation_doubt")) if pending else None,
    )


@router.get("/planning", response_model=PrimaryPlan)
def explain_planning(project_id: UUID, authorization: str | None = Header(default=None, alias="X-Project-Token")) -> PrimaryPlan:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            project = require_project_owner(session, project_id, token)
            return explain_primary_questions(session, project_id, expected_project_version=project.version, mode="initial")
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.get("", response_model=list[QuestionResponse])
def list_questions(project_id: UUID, authorization: str | None = Header(default=None, alias="X-Project-Token")) -> list[QuestionResponse]:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            rows = list(session.scalars(
                select(QuestionRecord)
                .where(QuestionRecord.project_id == project_id)
                .order_by(QuestionRecord.created_at, QuestionRecord.id)
            ))
            open_ids = [row.id for row in rows if row.state == "open"]
            pending = {row.question_id: row for row in session.scalars(select(AnswerRecord).where(
                AnswerRecord.project_id == project_id, AnswerRecord.question_id.in_(open_ids)))} if open_ids else {}
            return [_response(session, row, pending.get(row.id)) for row in rows]
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.post("/plan", response_model=list[QuestionResponse])
def plan_questions(
    project_id: UUID,
    request: PlanQuestionsRequest,
    authorization: str | None = Header(default=None, alias="X-Project-Token"),
) -> list[QuestionResponse]:
    token = owner_token(authorization)
    try:
        with measure_stage("primary_planning", project_id), session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            rows = plan_primary_questions(
                session, project_id,
                expected_project_version=request.expected_project_version,
                mode=request.mode,
            )
            response = [_response(session, row) for row in rows]
        if response:
            with postgres_workflow() as graph:
                ProjectService(engine(), graph).ensure_workflow_started(project_id)
        return response
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc
    except (PsycopgError, RuntimeError) as exc:
        raise HTTPException(status_code=503, detail="Workflow checkpoint is unavailable") from exc


@router.post("/stop", status_code=204)
def stop_primary_questions(
    project_id: UUID, request: DeferQuestionRequest, authorization: str | None = Header(default=None, alias="X-Project-Token"),
) -> None:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            stop_primary(session, project_id, expected_project_version=request.expected_project_version)
        with postgres_workflow() as graph:
            ProjectService(engine(), graph).ensure_workflow_started(project_id)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc
    except (PsycopgError, RuntimeError) as exc:
        raise HTTPException(status_code=503, detail="Workflow checkpoint is unavailable") from exc


@router.post("/{question_id}/defer", response_model=QuestionResponse)
def defer_project_question(
    project_id: UUID,
    question_id: UUID,
    request: DeferQuestionRequest,
    authorization: str | None = Header(default=None, alias="X-Project-Token"),
) -> QuestionResponse:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            row = defer_question(
                session, project_id, question_id, expected_project_version=request.expected_project_version
            )
            response = _response(session, row)
        with postgres_workflow() as graph:
            ProjectService(engine(), graph).ensure_workflow_started(project_id)
        return response
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc
    except (PsycopgError, RuntimeError) as exc:
        raise HTTPException(status_code=503, detail="Workflow checkpoint is unavailable") from exc

