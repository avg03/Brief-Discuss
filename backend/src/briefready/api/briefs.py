"""Owner-authenticated draft brief snapshots and editing."""

from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Path, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from briefready.api.common import engine, hidden_access_error, owner_token
from briefready.brief import client_brief_markdown
from briefready.brief_store import (
    bound_audit,
    bound_audits,
    brief_validation_status,
    finalize_reviewed_draft,
    review_generated_brief,
    save_manual_brief_snapshot,
    snapshot_audit_status,
)
from briefready.config import living_brief_enabled
from briefready.client_input import ClientText
from briefready.input_screening import screen_input
from briefready.db import session_scope
from briefready.errors import ModelOutputError, ModelUnavailableError
from briefready.models import BriefVersionRecord
from briefready.pdf_export import pdf_content_disposition, plain_brief_text, render_brief_pdf
from briefready.repository import ConflictError, NotFoundError
from briefready.review_service import generate_project_brief, retry_brief_verification
from briefready.security import ProjectAccessDenied, require_project_owner
from briefready.workflow_metrics import logger
from briefready.workflow_execution import claim_stage, finish_stage, stage_lease

router = APIRouter(prefix="/api/projects/{project_id}/brief", tags=["briefs"])


class GenerateBriefRequest(BaseModel):
    expected_project_version: int = Field(ge=1)


class EditBriefRequest(BaseModel):
    content_markdown: ClientText = Field(min_length=1, max_length=100000)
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
    history_available: bool = False
    verification_retry_available: bool = False


class BriefVersionSummary(BaseModel):
    version: int
    source_project_version: int
    created_at: datetime
    origin: str
    incomplete: bool
    review_status: str
    audit_status: Literal["validated", "unverified", "mismatch"]
    historical: bool


class BriefVersionPage(BaseModel):
    versions: list[BriefVersionSummary]
    next_before: int | None = None


class BriefVersionDetail(BriefVersionSummary):
    content_markdown: str


def _response(row: BriefVersionRecord, session=None) -> BriefResponse:
    response = BriefResponse.model_validate(row, from_attributes=True)
    response.content_markdown = client_brief_markdown(response.content_markdown)
    response.history_available = living_brief_enabled()
    if session is not None:
        audit = bound_audit(session, row)
        response.validation_status = brief_validation_status(session, row, report=audit)
        response.verification_retry_available = bool(audit and response.validation_status == "unvalidated_draft"
            and audit.result_json.get("reliability", {}).get("verification_retry_available"))
    return response


@contextmanager
def _history_session(project_id: UUID, authorization: str | None):
    if not living_brief_enabled():
        raise HTTPException(status_code=404, detail="Brief history is unavailable")
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            yield session
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


def _brief_versions(project_id: UUID):
    return select(BriefVersionRecord).where(BriefVersionRecord.project_id == project_id)


def _selected_version(session, project_id: UUID, version: int) -> BriefVersionRecord:
    row = session.scalar(_brief_versions(project_id).where(BriefVersionRecord.version == version))
    if row is None:
        raise HTTPException(status_code=404, detail="Brief version not found")
    return row


def _version_summary(session, row: BriefVersionRecord, report, latest: bool) -> BriefVersionSummary:
    created = row.created_at
    return BriefVersionSummary(version=row.version, source_project_version=row.source_project_version,
        created_at=created.replace(tzinfo=timezone.utc) if created.tzinfo is None else created,
        origin=row.origin, incomplete=row.incomplete, review_status=row.review_status,
        audit_status=snapshot_audit_status(row, report),
        historical=not latest or brief_validation_status(session, row, report=report) == "stale")


@router.get("/versions", response_model=BriefVersionPage)
def list_brief_versions(project_id: UUID, authorization: str | None = Header(default=None, alias="X-Project-Token"),
                        before: int | None = Query(default=None, ge=1), limit: int = Query(default=15, ge=1, le=50)):
    with _history_session(project_id, authorization) as session:
        query = _brief_versions(project_id).order_by(BriefVersionRecord.version.desc()).limit(limit + 1)
        if before is not None:
            query = query.where(BriefVersionRecord.version < before)
        rows = list(session.scalars(query))
        first_is_latest = bool(rows) and (before is None or session.scalar(select(BriefVersionRecord.id).where(
            BriefVersionRecord.project_id == project_id, BriefVersionRecord.version > rows[0].version).limit(1)) is None)
        reports = bound_audits(session, project_id, [row.id for row in rows[:limit]])
        return BriefVersionPage(
            versions=[_version_summary(session, row, reports.get(str(row.id)), latest=first_is_latest and index == 0)
                      for index, row in enumerate(rows[:limit])],
            next_before=rows[limit - 1].version if len(rows) > limit else None,
        )


@router.get("/versions/{version}", response_model=BriefVersionDetail)
def read_brief_version(project_id: UUID, version: int = Path(ge=1), authorization: str | None = Header(default=None, alias="X-Project-Token")):
    with _history_session(project_id, authorization) as session:
        row = _selected_version(session, project_id, version)
        newer = session.scalar(select(BriefVersionRecord.id).where(
            BriefVersionRecord.project_id == project_id, BriefVersionRecord.version > version).limit(1))
        summary = _version_summary(session, row, bound_audit(session, row), latest=newer is None)
        return BriefVersionDetail(**summary.model_dump(), content_markdown=client_brief_markdown(row.content_markdown))


def _snapshot_export_status(session, row: BriefVersionRecord, mode: str) -> str:
    status = snapshot_audit_status(row, bound_audit(session, row))
    if mode == "final" and (status != "validated" or row.review_status != "finalized_draft"):
        raise HTTPException(status_code=409, detail="Final export requires a finalized snapshot with a verified audit")
    return status


@router.get("/versions/{version}/pdf")
def export_brief_version_pdf(project_id: UUID, version: int = Path(ge=1),
                             authorization: str | None = Header(default=None, alias="X-Project-Token"), mode: Literal["draft", "final"] = "draft"):
    with _history_session(project_id, authorization) as session:
        row = _selected_version(session, project_id, version)
        _snapshot_export_status(session, row, mode)
    return _pdf_response(row, version)


@router.get("/versions/{version}/text")
def export_brief_version_text(project_id: UUID, version: int = Path(ge=1),
                              authorization: str | None = Header(default=None, alias="X-Project-Token"), mode: Literal["draft", "final"] = "draft"):
    with _history_session(project_id, authorization) as session:
        row = _selected_version(session, project_id, version)
        status = _snapshot_export_status(session, row, mode)
        finalized = status == "validated" and row.review_status == "finalized_draft"
        label = "Finalized brief" if finalized else "Brief snapshot"
        completeness = ", incomplete" if row.incomplete else ""
        return Response(content=f"{label} · Version {version} ({status}{completeness})\n\n"
                        + plain_brief_text(row.content_markdown), media_type="text/plain", headers={
                            "Content-Disposition": f'attachment; filename="briefready-v{version}.txt"',
                            "Cache-Control": "private, no-store",
                        })


def _pdf_response(row: BriefVersionRecord, version: int | None = None) -> Response:
    try:
        pdf = render_brief_pdf(row)
        if not isinstance(pdf, bytes) or not pdf.startswith(b"%PDF-") or not pdf.rstrip().endswith(b"%%EOF"):
            raise RuntimeError("Incomplete PDF")
    except Exception as exc:
        logger.info("pdf_export_failed project_id=%s brief_id=%s category=%s", row.project_id, row.id, type(exc).__name__)
        raise HTTPException(status_code=503, detail={
            "code": "pdf_export_unavailable",
            "message": "PDF export is temporarily unavailable. You can still read, copy, or download the brief as text.",
        }) from exc
    return Response(content=pdf, media_type="application/pdf", headers={
        "Content-Disposition": pdf_content_disposition(row.content_markdown, version=version),
        "Cache-Control": "private, no-store",
    })


@router.get("", response_model=BriefResponse)
def get_brief(project_id: UUID, authorization: str | None = Header(default=None, alias="X-Project-Token")) -> BriefResponse:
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
def get_brief_pdf(project_id: UUID, authorization: str | None = Header(default=None, alias="X-Project-Token"),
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
        return _pdf_response(row)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.get("/text")
def get_brief_text(project_id: UUID, authorization: str | None = Header(default=None, alias="X-Project-Token")) -> Response:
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
    authorization: str | None = Header(default=None, alias="X-Project-Token"),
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


@router.post("/verify", response_model=BriefResponse)
def verify_saved_brief(project_id: UUID, request: GenerateBriefRequest,
                       authorization: str | None = Header(default=None, alias="X-Project-Token")) -> BriefResponse:
    token = owner_token(authorization)
    try:
        db = engine()
        with session_scope(db) as session:
            require_project_owner(session, project_id, token)
        claim = claim_stage(db, project_id, request.expected_project_version, "verify_saved_brief", "independent")
        if claim is None:
            return get_brief(project_id, authorization)
        try:
            with stage_lease(claim):
                row = retry_brief_verification(db, project_id, request.expected_project_version)
        except Exception as exc:
            finish_stage(db, claim, error=exc)
            raise
        finish_stage(db, claim, result=row)
        with session_scope(db) as session:
            return _response(row, session)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ModelOutputError, ModelUnavailableError, SQLAlchemyError) as exc:
        raise HTTPException(status_code=503, detail="Final verification is temporarily unavailable. Your draft is still available.") from exc


@router.patch("", response_model=BriefResponse)
def edit_brief(
    project_id: UUID,
    request: EditBriefRequest,
    authorization: str | None = Header(default=None, alias="X-Project-Token"),
) -> BriefResponse:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            screen_input("What should the edited project brief say?", request.content_markdown)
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
    authorization: str | None = Header(default=None, alias="X-Project-Token"),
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
    authorization: str | None = Header(default=None, alias="X-Project-Token"),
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

