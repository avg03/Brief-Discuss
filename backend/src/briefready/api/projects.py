"""Owner-authenticated project endpoints."""

from datetime import datetime
from typing import Annotated
from uuid import UUID
from briefready.workflow_metrics import logger, measure_stage

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from psycopg import Error as PsycopgError
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from briefready.api.common import engine, hidden_access_error, owner_token
from briefready.api.auth import Account, workspace_account
from briefready.checkpoint import postgres_workflow
from briefready.client_input import ClientText
from briefready.contracts import ConversationDoubtProof, SpokenAnswer
from briefready.db import session_scope
from briefready.errors import AnswerInterpretationPending, ModelUnavailableError
from briefready.input_screening import INTAKE_QUESTION, screen_input
from briefready.models import QuestionRecord, SourceRecord
from briefready.public_trial import budget_exhausted, screening_charge_nanos, trial_has_headroom, trial_settings
from briefready.api.questions import QuestionResponse, _response as question_response
from briefready.repository import ConflictError, NotFoundError
from briefready.security import ProjectAccessDenied, require_project_owner
from briefready.service import ProjectService
from briefready.workflow_status import WorkflowStatus, workflow_status
from briefready.workflow_advance import advance_project_workflow

router = APIRouter(prefix="/api/projects", tags=["projects"])


class CreateProjectRequest(BaseModel):
    raw_request: ClientText = Field(min_length=1, max_length=30000)
    recognized_text: ClientText | None = Field(default=None, min_length=1, max_length=30000)


class CreateProjectResponse(BaseModel):
    project_id: UUID
    source_id: UUID
    version: int
    owner_token: str


class ProjectResponse(BaseModel):
    project_id: UUID
    status: str
    version: int
    secondary_rounds_used: int
    secondary_questions_asked: int
    secondary_stopped: bool
    raw_request: str
    created_at: datetime
    updated_at: datetime


class ProjectStatusResponse(BaseModel):
    project_id: UUID
    status: str
    version: int
    secondary_rounds_used: int
    secondary_questions_asked: int
    secondary_stopped: bool


class SubmitAnswerRequest(BaseModel):
    raw_text: ClientText = Field(min_length=1, max_length=30000)
    expected_project_version: int = Field(ge=1)
    voice: SpokenAnswer | None = None
    conversation_doubt: ConversationDoubtProof | None = None


class SubmitAnswerResponse(BaseModel):
    answer_id: UUID
    duplicate: bool
    workflow: WorkflowStatus | None = None
    completed_question: QuestionResponse | None = None
    next_question: QuestionResponse | None = None


class AdvanceWorkflowRequest(BaseModel):
    expected_project_version: int = Field(ge=1)


@router.post("", response_model=CreateProjectResponse, status_code=status.HTTP_201_CREATED)
def create_project(request: CreateProjectRequest, response: Response,
                   account: Annotated[Account | None, Depends(workspace_account)]) -> CreateProjectResponse:
    try:
        db = engine()
        trial = trial_settings() if account is None else None
        if trial is not None and not trial_has_headroom(db, trial, extra_nanos=screening_charge_nanos()):
            raise budget_exhausted()
        screen_input(INTAKE_QUESTION, request.raw_request, request.recognized_text, guest_engine=db if account is None else None)
        created = ProjectService(db).create_user_project(
            request.raw_request, recognized_text=request.recognized_text,
            owner_account_id=account.id if account else None, trial=trial,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc
    response.headers["Cache-Control"] = "private, no-store"
    return CreateProjectResponse(
        project_id=created.project_id,
        source_id=created.source_id,
        version=created.version,
        owner_token=created.owner_token,
    )


@router.get("/{project_id}", response_model=ProjectResponse)
def read_project(project_id: UUID, authorization: str | None = Header(default=None, alias="X-Project-Token")) -> ProjectResponse:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            project = require_project_owner(session, project_id, token)
            source = session.scalar(
                select(SourceRecord)
                .where(SourceRecord.project_id == project_id, SourceRecord.kind == "original")
                .order_by(SourceRecord.created_at, SourceRecord.id)
                .limit(1)
            )
            if source is None:
                raise HTTPException(status_code=409, detail="Project source is missing")
            return ProjectResponse(
                project_id=project.id,
                status=project.status,
                version=project.version,
                secondary_rounds_used=project.secondary_rounds_used,
                secondary_questions_asked=project.secondary_questions_asked,
                secondary_stopped=project.secondary_stopped,
                raw_request=source.raw_text,
                created_at=project.created_at,
                updated_at=project.updated_at,
            )
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.get("/{project_id}/status", response_model=ProjectStatusResponse)
def read_project_status(project_id: UUID, authorization: str | None = Header(default=None, alias="X-Project-Token")) -> ProjectStatusResponse:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            project = require_project_owner(session, project_id, token)
            return ProjectStatusResponse(
                project_id=project.id,
                status=project.status,
                version=project.version,
                secondary_rounds_used=project.secondary_rounds_used,
                secondary_questions_asked=project.secondary_questions_asked,
                secondary_stopped=project.secondary_stopped,
            )
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.get("/{project_id}/workflow", response_model=WorkflowStatus)
def read_workflow_status(project_id: UUID, authorization: str | None = Header(default=None, alias="X-Project-Token")) -> WorkflowStatus:
    token = owner_token(authorization)
    try:
        db = engine()
        for _ in range(2):
            try:
                with session_scope(db) as session:
                    require_project_owner(session, project_id, token)
                    return workflow_status(session, project_id)
            except ConflictError:
                continue
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc
    raise HTTPException(status_code=409, detail="Project changed while loading workflow status; refresh and retry")


@router.post("/{project_id}/workflow/advance", response_model=WorkflowStatus)
def advance_workflow(
    project_id: UUID, request: AdvanceWorkflowRequest, authorization: str | None = Header(default=None, alias="X-Project-Token"),
) -> WorkflowStatus:
    token = owner_token(authorization)
    try:
        db = engine()
        with session_scope(db) as session:
            require_project_owner(session, project_id, token)

        def ensure_questions(current_id: UUID) -> None:
            with postgres_workflow() as graph:
                ProjectService(db, graph).ensure_workflow_started(current_id)

        return advance_project_workflow(db, project_id, request.expected_project_version,
                                        ensure_questions=ensure_questions)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ModelUnavailableError as exc:
        raise HTTPException(status_code=503, detail={"code": exc.failure.code, "message": exc.failure.message}) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc
    except PsycopgError as exc:
        raise HTTPException(status_code=503, detail="Workflow checkpoint is unavailable") from exc


@router.post("/{project_id}/questions/{question_id}/answers", response_model=SubmitAnswerResponse,
             response_model_exclude_none=True)
def answer_question(
    project_id: UUID,
    question_id: UUID,
    request: SubmitAnswerRequest,
    authorization: str | None = Header(default=None, alias="X-Project-Token"),
    idempotency_key: str = Header(alias="Idempotency-Key"),
) -> SubmitAnswerResponse:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            question = session.get(QuestionRecord, question_id)
            if question is None or question.project_id != project_id:
                raise NotFoundError("Question not found in project")
        screen_input(question.prompt, request.raw_text, request.voice.recognized_text if request.voice else None)
        with measure_stage("answer_reconciliation", project_id):
            result = ProjectService(engine()).submit_project_answer(
                project_id,
                question_id,
                request.raw_text,
                idempotency_key,
                token,
                expected_project_version=request.expected_project_version,
                voice=request.voice,
                conversation_doubt=request.conversation_doubt,
            )
        try:
            with postgres_workflow() as graph:
                ProjectService(engine(), graph).ensure_workflow_started(project_id)
        except PsycopgError:
            logger.info("answer_checkpoint_pending project_id=%s question_id=%s", project_id, question_id)
        with session_scope(engine()) as session:
            question = session.get(QuestionRecord, question_id)
            if question and "adaptive_question" in question.planning_metadata:
                workflow = workflow_status(session, project_id)
                upcoming = session.get(QuestionRecord, workflow.open_question_ids[0]) if workflow.open_question_ids else None
                return SubmitAnswerResponse(answer_id=result.answer.id, duplicate=result.duplicate, workflow=workflow,
                    completed_question=question_response(session, question),
                    next_question=question_response(session, upcoming) if upcoming else None)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except AnswerInterpretationPending as exc:
        raise HTTPException(status_code=503, detail={
            "code": "answer_interpretation_pending",
            "message": "Your answer is saved. We couldn't finish interpreting it. You can retry or skip this question.",
        }) from exc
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
    return SubmitAnswerResponse(answer_id=result.answer.id, duplicate=result.duplicate)

