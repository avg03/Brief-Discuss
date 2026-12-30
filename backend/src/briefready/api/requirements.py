"""Owner-authenticated requirement review routes."""

from uuid import UUID

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from briefready.api.common import engine, hidden_access_error, owner_token
from briefready.client_input import ClientText
from briefready.input_screening import screen_input
from briefready.contracts import RequirementOrigin, RequirementStatus
from briefready.db import session_scope
from briefready.models import EvidenceRecord, RequirementRecord
from briefready.repository import ConflictError, NotFoundError
from briefready.requirement_review import revise_requirement
from briefready.security import ProjectAccessDenied, require_project_owner
from briefready.decision_coverage import catalog_coverage

router = APIRouter(prefix="/api/projects/{project_id}/requirements", tags=["requirements"])


class EvidenceResponse(BaseModel):
    source_id: UUID | None
    answer_id: UUID | None
    start: int
    end: int
    quote: str


class RequirementResponse(BaseModel):
    id: UUID
    text: str
    status: RequirementStatus
    origin: RequirementOrigin
    version: int
    evidence: list[EvidenceResponse]
    decision_coverage: dict = Field(default_factory=dict)
    resolved_gap: bool = False


class ReviseRequirementRequest(BaseModel):
    text: ClientText = Field(min_length=1, max_length=5000)
    status: RequirementStatus
    expected_version: int = Field(ge=1)
    confirm_as_client: bool = False


def _current_evidence(session: Session, requirement: RequirementRecord) -> list[EvidenceResponse]:
    rows = session.scalars(
        select(EvidenceRecord)
        .where(
            EvidenceRecord.requirement_id == requirement.id,
            EvidenceRecord.requirement_version == requirement.version,
        )
        .order_by(EvidenceRecord.start_offset, EvidenceRecord.id)
    )
    return [
        EvidenceResponse(
            source_id=row.source_id,
            answer_id=row.answer_id,
            start=row.start_offset,
            end=row.end_offset,
            quote=row.quote,
        )
        for row in rows
    ]


def _response(session: Session, requirement: RequirementRecord, resolved_gaps: set[UUID] | None = None) -> RequirementResponse:
    if resolved_gaps is None:
        resolved_gaps = set(catalog_coverage(session, requirement.project_id).resolved_gap_ids)
    return RequirementResponse(
        id=requirement.id,
        text=requirement.text,
        status=requirement.status,
        origin=requirement.origin,
        version=requirement.version,
        evidence=_current_evidence(session, requirement),
        decision_coverage=requirement.decision_coverage or {},
        resolved_gap=requirement.id in resolved_gaps,
    )


@router.get("", response_model=list[RequirementResponse])
def list_requirements(project_id: UUID, authorization: str | None = Header(default=None, alias="X-Project-Token")) -> list[RequirementResponse]:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            rows = session.scalars(
                select(RequirementRecord)
                .where(RequirementRecord.project_id == project_id)
                .order_by(RequirementRecord.created_at, RequirementRecord.id)
            )
            resolved_gaps = set(catalog_coverage(session, project_id).resolved_gap_ids)
            return [_response(session, row, resolved_gaps) for row in rows]
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.patch("/{requirement_id}", response_model=RequirementResponse)
def update_requirement(
    project_id: UUID,
    requirement_id: UUID,
    request: ReviseRequirementRequest,
    authorization: str | None = Header(default=None, alias="X-Project-Token"),
) -> RequirementResponse:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            screen_input("How should this project requirement be worded?", request.text)
            requirement = revise_requirement(
                session,
                project_id,
                requirement_id,
                new_text=request.text,
                new_status=request.status,
                expected_requirement_version=request.expected_version,
                confirm_as_client=request.confirm_as_client,
            )
            return _response(session, requirement)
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

