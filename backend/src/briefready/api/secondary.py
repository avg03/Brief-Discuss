"""Owner-authenticated secondary clarification controls."""

from uuid import UUID

from fastapi import APIRouter, Header, HTTPException
from psycopg import Error as PsycopgError
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError

from briefready.api.common import engine, hidden_access_error, owner_token
from briefready.api.questions import QuestionResponse, _response as question_response
from briefready.checkpoint import postgres_workflow
from briefready.db import session_scope
from briefready.repository import ConflictError, NotFoundError
from briefready.secondary_store import schedule_secondary, stop_secondary
from briefready.security import ProjectAccessDenied, require_project_owner
from briefready.service import ProjectService

router = APIRouter(prefix="/api/projects/{project_id}/secondary", tags=["secondary"])


class SecondaryActionRequest(BaseModel):
    expected_project_version: int = Field(ge=1)


class StopResponse(BaseModel):
    project_id: UUID
    stopped: bool
    version: int


@router.post("/plan", response_model=list[QuestionResponse])
def plan_secondary(
    project_id: UUID,
    request: SecondaryActionRequest,
    authorization: str | None = Header(default=None, alias="X-Project-Token"),
) -> list[QuestionResponse]:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            rows = schedule_secondary(
                session, project_id, expected_project_version=request.expected_project_version
            )
            response = [question_response(session, row) for row in rows]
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
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc
    except (PsycopgError, RuntimeError) as exc:
        raise HTTPException(status_code=503, detail="Workflow checkpoint is unavailable") from exc


@router.post("/stop", response_model=StopResponse)
def stop_secondary_questions(
    project_id: UUID,
    request: SecondaryActionRequest,
    authorization: str | None = Header(default=None, alias="X-Project-Token"),
) -> StopResponse:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            project = stop_secondary(
                session, project_id, expected_project_version=request.expected_project_version
            )
            response = StopResponse(project_id=project.id, stopped=project.secondary_stopped, version=project.version)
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

