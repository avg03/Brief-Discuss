"""Owner-authenticated virtual-freelancer review."""

from uuid import UUID

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from briefready.api.common import engine, hidden_access_error, owner_token
from briefready.db import session_scope
from briefready.models import SimulationRunRecord
from briefready.repository import ConflictError, NotFoundError
from briefready.security import ProjectAccessDenied, require_project_owner
from briefready.review_service import run_freelancer_review
from briefready.simulation import SimulationResult
from briefready.simulation_store import scope_fingerprint

router = APIRouter(prefix="/api/projects/{project_id}/simulation", tags=["simulation"])


class SimulateRequest(BaseModel):
    expected_project_version: int = Field(ge=1)


class SimulationResponse(BaseModel):
    id: UUID
    project_version: int
    stale: bool
    result: SimulationResult


def _response(row: SimulationRunRecord, current_scope_fingerprint: str) -> SimulationResponse:
    return SimulationResponse(
        id=row.id,
        project_version=row.project_version,
        stale=row.scope_fingerprint != current_scope_fingerprint,
        result=SimulationResult.model_validate(row.result_json),
    )


@router.get("", response_model=SimulationResponse)
def get_simulation(project_id: UUID, authorization: str | None = Header(default=None)) -> SimulationResponse:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            project = require_project_owner(session, project_id, token)
            row = session.scalar(
                select(SimulationRunRecord)
                .where(SimulationRunRecord.project_id == project_id)
                .order_by(SimulationRunRecord.created_at.desc(), SimulationRunRecord.id.desc())
                .limit(1)
            )
            if row is None:
                raise HTTPException(status_code=404, detail="Simulation not run")
            return _response(row, scope_fingerprint(session, project_id))
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.post("", response_model=SimulationResponse)
def run_simulation(
    project_id: UUID,
    request: SimulateRequest,
    authorization: str | None = Header(default=None),
) -> SimulationResponse:
    """Review evidenced Confirmed scope, with a rule-based fallback."""
    token = owner_token(authorization)
    try:
        db = engine()
        with session_scope(db) as session:
            require_project_owner(session, project_id, token)
        saved = run_freelancer_review(db, project_id, request.expected_project_version)
        with session_scope(db) as session:
            return _response(saved, scope_fingerprint(session, project_id))
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc

