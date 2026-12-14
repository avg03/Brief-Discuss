"""Owner-managed, non-expiring read-only brief shares."""

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError

from briefready.api.common import engine, hidden_access_error, owner_token
from briefready.brief import client_brief_markdown
from briefready.brief_store import bound_audit, snapshot_audit_status
from briefready.db import session_scope
from briefready.models import BriefShareRecord
from briefready.repository import ConflictError, NotFoundError
from briefready.security import ProjectAccessDenied, require_project_owner
from briefready.share_store import ShareAccessDenied, create_share, list_shares, require_share_access, revoke_share

owner_router = APIRouter(prefix="/api/projects/{project_id}/shares", tags=["shares"])
public_router = APIRouter(prefix="/api/shares", tags=["shares"])


class CreateShareRequest(BaseModel):
    brief_id: UUID
    expected_project_version: int = Field(ge=1)


class RevokeShareRequest(BaseModel):
    expected_project_version: int = Field(ge=1)


class ShareMetadata(BaseModel):
    id: UUID
    brief_id: UUID
    created_at: datetime
    revoked_at: datetime | None


class CreatedShareResponse(ShareMetadata):
    share_token: str
    frontend_path: str


class SharedBriefResponse(BaseModel):
    share_id: UUID
    brief_version: int
    content_markdown: str
    incomplete: bool
    review_status: str


def _metadata(row: BriefShareRecord) -> ShareMetadata:
    return ShareMetadata.model_validate(row, from_attributes=True)


@owner_router.post("", response_model=CreatedShareResponse, status_code=201)
def create_brief_share(
    project_id: UUID,
    request: CreateShareRequest,
    response: Response,
    authorization: str | None = Header(default=None, alias="X-Project-Token"),
) -> CreatedShareResponse:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            created = create_share(
                session, project_id, request.brief_id,
                expected_project_version=request.expected_project_version,
            )
            row, secret = created.row, created.token
            result = CreatedShareResponse(
                **_metadata(row).model_dump(),
                share_token=secret,
                frontend_path=f"/share/{row.id}#{secret}",
            )
        response.headers["Cache-Control"] = "private, no-store"
        return result
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@owner_router.get("", response_model=list[ShareMetadata])
def get_project_shares(project_id: UUID, authorization: str | None = Header(default=None, alias="X-Project-Token")) -> list[ShareMetadata]:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            return [_metadata(row) for row in list_shares(session, project_id)]
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@owner_router.post("/{share_id}/revoke", response_model=ShareMetadata)
def revoke_brief_share(
    project_id: UUID,
    share_id: UUID,
    request: RevokeShareRequest,
    authorization: str | None = Header(default=None, alias="X-Project-Token"),
) -> ShareMetadata:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            row = revoke_share(
                session, project_id, share_id,
                expected_project_version=request.expected_project_version,
            )
            return _metadata(row)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@public_router.get("/{share_id}", response_model=SharedBriefResponse)
def read_shared_brief(
    share_id: UUID,
    response: Response,
    x_share_token: str | None = Header(default=None),
) -> SharedBriefResponse:
    if not x_share_token or len(x_share_token) > 128:
        raise HTTPException(status_code=404, detail="Share not found")
    try:
        with session_scope(engine()) as session:
            brief = require_share_access(session, share_id, x_share_token)
            result = SharedBriefResponse(
                share_id=share_id,
                brief_version=brief.version,
                content_markdown=client_brief_markdown(brief.content_markdown),
                incomplete=brief.incomplete,
                review_status=brief.review_status if (
                    brief.review_status != "finalized_draft"
                    or snapshot_audit_status(brief, bound_audit(session, brief)) == "validated"
                ) else "unvalidated_draft",
            )
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return result
    except ShareAccessDenied as exc:
        raise HTTPException(status_code=404, detail="Share not found") from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc
