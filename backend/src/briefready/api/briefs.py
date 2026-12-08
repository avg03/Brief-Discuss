"""Owner-authenticated draft brief snapshots and editing."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from briefready.api.common import engine, hidden_access_error, owner_token
from briefready.brief import client_brief_markdown
from briefready.brief_store import (
    brief_validation_status,
    finalize_reviewed_draft,
    review_generated_brief,
    save_manual_brief_snapshot,
)
from briefready.db import session_scope
from briefready.models import BriefVersionRecord
from briefready.pdf_export import pdf_content_disposition, plain_brief_text, render_brief_pdf
from briefready.repository import ConflictError, NotFoundError
from briefready.review_service import generate_project_brief
from briefready.security import ProjectAccessDenied, require_project_owner

router = APIRouter(prefix="/api/projects/{project_id}/brief", tags=["briefs"])


class GenerateBriefRequest(BaseModel):
    expected_project_version: int = Field(ge=1)


class EditBriefRequest(BaseModel):
    content_markdown: str = Field(min_length=1, max_length=100000)
    expected_project_version: int = Field(ge=1)


class ReviewBriefRequest(BaseModel):
    confirm_review: Literal[True]
    allow_incomplete: bool = False
    expected_project_version: int = Field(ge=1)


class FinalizeBriefRequest(BaseModel):
    confirm_finalize: Literal[True]
    allow_incomplete: bool = False
    acknowledge_unknown_quality: bool = False
    expected_project_version: int = Field(ge=1)


class BriefResponse(BaseModel):
    id: UUID
    project_id: UUID
    version: int
    source_project_version: int
    content_markdown: str
    incomplete: bool
    origin: str
    review_status: str
    created_at: datetime
    validation_status: Literal["generated_draft", "unvalidated_draft", "validated", "stale"] = "generated_draft"


def _response(row: BriefVersionRecord, session=None) -> BriefResponse:
    response = BriefResponse.model_validate(row, from_attributes=True)
    response.content_markdown = client_brief_markdown(response.content_markdown)
    if session is not None:
        response.validation_status = brief_validation_status(session, row)
    return response


@router.get("", response_model=BriefResponse)
def get_brief(project_id: UUID, authorization: str | None = Header(default=None)) -> BriefResponse:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            row = session.scalar(
                select(BriefVersionRecord)
                .where(BriefVersionRecord.project_id == project_id)
                .order_by(BriefVersionRecord.version.desc())
                .limit(1)
            )
            if row is None:
                raise HTTPException(status_code=404, detail="Brief not generated")
            return _response(row, session)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.get("/pdf")
def get_brief_pdf(project_id: UUID, authorization: str | None = Header(default=None),
                  mode: Literal["draft", "final"] = "draft") -> Response:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            row = session.scalar(
                select(BriefVersionRecord)
                .where(BriefVersionRecord.project_id == project_id)
                .order_by(BriefVersionRecord.version.desc())
                .limit(1)
            )
            if row is None:
                raise HTTPException(status_code=404, detail="Brief not generated")
            if mode == "final" and (brief_validation_status(session, row) != "validated"
                                    or row.review_status != "finalized_draft"):
                raise HTTPException(status_code=409, detail="Final PDF requires a current, finalized, validated brief")
            try:
                pdf = render_brief_pdf(row)
            except (ImportError, OSError, RuntimeError) as exc:
                raise HTTPException(status_code=503, detail="PDF rendering is unavailable") from exc
            return Response(
                content=pdf,
                media_type="application/pdf",
                headers={
                    "Content-Disposition": pdf_content_disposition(row.content_markdown),
                    "Cache-Control": "private, no-store",
                },
            )
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.get("/text")
def get_brief_text(project_id: UUID, authorization: str | None = Header(default=None)) -> Response:
    brief = get_brief(project_id, authorization)
    return Response(
        content=f"Project Brief Draft ({brief.validation_status.replace('_', ' ')})\n\n"
                + plain_brief_text(brief.content_markdown),
        media_type="text/plain",
        headers={
            "Content-Disposition": 'attachment; filename="briefready-draft.txt"',
            "Cache-Control": "private, no-store",
        },
    )


@router.post("", response_model=BriefResponse)
def generate_brief(
    project_id: UUID,
    request: GenerateBriefRequest,
    authorization: str | None = Header(default=None),
) -> BriefResponse:
    token = owner_token(authorization)
    try:
        db = engine()
        with session_scope(db) as session:
            require_project_owner(session, project_id, token)
        row = generate_project_brief(db, project_id, request.expected_project_version)
        with session_scope(db) as session:
            return _response(row, session)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.patch("", response_model=BriefResponse)
def edit_brief(
    project_id: UUID,
    request: EditBriefRequest,
    authorization: str | None = Header(default=None),
) -> BriefResponse:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            row = save_manual_brief_snapshot(
                session,
                project_id,
                request.content_markdown,
                expected_project_version=request.expected_project_version,
            )
            return _response(row, session)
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


@router.post("/review", response_model=BriefResponse)
def review_brief(
    project_id: UUID,
    request: ReviewBriefRequest,
    authorization: str | None = Header(default=None),
) -> BriefResponse:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            row = review_generated_brief(
                session,
                project_id,
                expected_project_version=request.expected_project_version,
                allow_incomplete=request.allow_incomplete,
            )
            return _response(row, session)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.post("/finalize", response_model=BriefResponse)
def finalize_brief(
    project_id: UUID,
    request: FinalizeBriefRequest,
    authorization: str | None = Header(default=None),
) -> BriefResponse:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            row = finalize_reviewed_draft(
                session, project_id,
                expected_project_version=request.expected_project_version,
                allow_incomplete=request.allow_incomplete,
                acknowledge_unknown_quality=request.acknowledge_unknown_quality,
                require_validated=True,
            )
            return _response(row, session)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc

