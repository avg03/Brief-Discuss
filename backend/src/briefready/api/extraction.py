"""Owner-authenticated external-AI extraction request."""

import logging
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from briefready.api.common import engine, hidden_access_error, owner_token
from briefready.db import session_scope
from briefready.errors import ModelConfigurationError, ModelOutputError, ModelUnavailableError
from briefready.extraction import extract_requirements
from briefready.extraction_store import apply_extraction
from briefready.models import ProjectRecord, SourceRecord
from briefready.primary_nlu import interpret_primary
from briefready.primary_turn import initialize_intake
from briefready.repository import ConflictError
from briefready.security import ProjectAccessDenied, require_project_owner
from briefready.workflow_metrics import measure_stage

router = APIRouter(prefix="/api/projects/{project_id}", tags=["extraction"])
logger = logging.getLogger(__name__)


class ExtractRequest(BaseModel):
    expected_project_version: int = Field(ge=1)


class ExtractResponse(BaseModel):
    project_id: UUID
    requirement_ids: list[UUID]
    version: int


def _idempotent_intake(project: ProjectRecord | None, source_id: UUID, expected_version: int) -> ExtractResponse | None:
    messages = (project.primary_dialogue or {}).get("messages") or {} if project else {}
    if (project is not None and project.primary_dialogue is not None
            and project.version == expected_version + 1
            and len(messages) == 1 and str(source_id) in messages):
        return ExtractResponse(project_id=project.id, requirement_ids=[], version=project.version)
    return None


@router.post("/extract", response_model=ExtractResponse)
def extract_project(
    project_id: UUID,
    request: ExtractRequest,
    authorization: str | None = Header(default=None, alias="X-Project-Token"),
) -> ExtractResponse:
    """Send the original request to the configured AI provider for structured extraction.

    The client UI must explain external AI processing before calling this route.
    """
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
                raise ConflictError("Project has no original request")
            source_id, raw_text = source.id, source.raw_text
            adaptive = project.primary_dialogue is not None
            if cached := _idempotent_intake(project, source_id, request.expected_project_version):
                return cached
            if project.version != request.expected_project_version:
                raise ConflictError("Project version changed; refresh before extracting")
            if adaptive and project.primary_dialogue["messages"]:
                raise ConflictError("Primary intake has already been interpreted")
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc

    try:
        # Lazy import keeps the health endpoint available before optional AI setup.
        from briefready.model_provider import model_provider_from_env

        with measure_stage("extraction", project_id):
            if adaptive:
                delta = interpret_primary(raw_text, project_id=project_id)
            else:
                result = extract_requirements(raw_text, model_provider_from_env(), project_id=project_id)
    except ModelConfigurationError as exc:
        raise HTTPException(status_code=503, detail={"code": "invalid_configuration",
            "message": "AI review is unavailable. Your original request is saved."}) from exc
    except (ImportError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="AI provider is not configured") from exc
    except ModelUnavailableError as exc:
        raise HTTPException(status_code=503, detail={"code": exc.failure.code,
            "message": "AI review is temporarily unavailable. Your original request is saved. Try again to continue."}) from exc
    except ModelOutputError as exc:
        # ModelOutputError messages are fixed validation reasons; never log request text or model output.
        logger.warning("Extraction model output rejected project_id=%s code=%s", project_id, exc.code)
        raise HTTPException(status_code=502, detail={"code": "malformed_model_response",
            "message": "AI review could not finish. Your original request is saved. Try again to continue."}) from exc

    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            if adaptive:
                project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
                version = initialize_intake(session, project, session.get(SourceRecord, source_id), delta,
                                            request.expected_project_version)
                return ExtractResponse(project_id=project_id, requirement_ids=[], version=version)
            created = apply_extraction(
                session,
                project_id,
                source_id,
                result,
                expected_project_version=request.expected_project_version,
            )
            requirement_ids = [row.id for row in created]
            new_version = request.expected_project_version + 1
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except ConflictError as exc:
        if adaptive:
            with session_scope(engine()) as session:
                if cached := _idempotent_intake(session.get(ProjectRecord, project_id), source_id, request.expected_project_version):
                    return cached
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ModelOutputError as exc:
        raise HTTPException(status_code=502, detail="Extraction evidence failed validation") from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc
    return ExtractResponse(project_id=project_id, requirement_ids=requirement_ids, version=new_version)

