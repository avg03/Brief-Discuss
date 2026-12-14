"""Owner-authenticated provisional quality reports."""

from uuid import UUID

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from briefready.api.common import engine, hidden_access_error, owner_token
from briefready.db import session_scope
from briefready.models import QualityRunRecord
from briefready.quality_store import QualityReport
from briefready.repository import ConflictError, NotFoundError
from briefready.security import ProjectAccessDenied, require_project_owner
from briefready.review_service import run_quality_audit

router = APIRouter(prefix="/api/projects/{project_id}/quality", tags=["quality"])


class ValidateRequest(BaseModel):
    expected_project_version: int = Field(ge=1)


class QualityResponse(BaseModel):
    id: UUID
    project_version: int
    stale: bool
    report: QualityReport


def _response(row: QualityRunRecord, current_version: int) -> QualityResponse:
    return QualityResponse(
        id=row.id,
        project_version=row.project_version,
        stale=row.project_version != current_version,
        report=QualityReport.model_validate(row.result_json),
    )


@router.get("", response_model=QualityResponse)
def get_quality(project_id: UUID, authorization: str | None = Header(default=None, alias="X-Project-Token")) -> QualityResponse:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            project = require_project_owner(session, project_id, token)
            run = session.scalar(
                select(QualityRunRecord)
                .where(QualityRunRecord.project_id == project_id)
                .order_by(QualityRunRecord.created_at.desc(), QualityRunRecord.id.desc())
                .limit(1)
            )
            if run is None:
                raise HTTPException(status_code=404, detail="Quality report not available")
            return _response(run, project.version)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.post("", response_model=QualityResponse)
def validate_project(
    project_id: UUID,
    request: ValidateRequest,
    authorization: str | None = Header(default=None, alias="X-Project-Token"),
) -> QualityResponse:
    token = owner_token(authorization)
    try:
        db = engine()
        with session_scope(db) as session:
            require_project_owner(session, project_id, token)
        run = run_quality_audit(db, project_id, request.expected_project_version)
        return _response(run, request.expected_project_version)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc

