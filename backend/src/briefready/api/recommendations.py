"""Owner-only approval of optional recommendations."""

from uuid import UUID

from fastapi import APIRouter, Header, HTTPException
from sqlalchemy.exc import SQLAlchemyError

from briefready.api.common import engine, hidden_access_error, owner_token
from briefready.config import intelligence_upgrade_enabled
from briefready.db import session_scope
from briefready.recommendations import RecommendationBatch, record_recommendations
from briefready.repository import ConflictError
from briefready.security import ProjectAccessDenied

router = APIRouter(prefix="/api/projects/{project_id}/recommendations", tags=["recommendations"])


@router.post("")
def save_recommendations(project_id: UUID, batch: RecommendationBatch,
                         authorization: str | None = Header(default=None, alias="X-Project-Token")) -> dict[str, int]:
    if not intelligence_upgrade_enabled():
        raise HTTPException(status_code=404, detail="Recommendations are unavailable")
    try:
        with session_scope(engine()) as session:
            return {"project_version": record_recommendations(session, project_id, owner_token(authorization), batch)}
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc
