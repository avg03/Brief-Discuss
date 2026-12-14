"""Owner-only exchange for short-lived regional Azure Speech credentials."""

from collections import deque
import os
import re
from threading import Lock
from time import monotonic
from uuid import UUID

import httpx
from fastapi import APIRouter, Header, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError

from briefready.api.common import engine, hidden_access_error, owner_token
from briefready.db import session_scope
from briefready.security import ProjectAccessDenied, require_project_owner
from briefready.workflow_metrics import measure_stage, record_provider_attempt


router = APIRouter(prefix="/api/projects/{project_id}/speech", tags=["speech"])
_issuance: deque[tuple[float, UUID]] = deque()
_lock = Lock()
_window_seconds = 60
_project_limit = 6
_process_limit = 30


class SpeechToken(BaseModel):
    token: str = Field(repr=False)
    region: str
    reuse_for_seconds: int = 480


def _reserve(project_id: UUID) -> None:
    with _lock:
        now = monotonic()
        while _issuance and now - _issuance[0][0] >= _window_seconds:
            _issuance.popleft()
        if len(_issuance) >= _process_limit or sum(key == project_id for _, key in _issuance) >= _project_limit:
            raise HTTPException(status_code=429, detail="Speech credential limit reached. Try again shortly.",
                                headers={"Retry-After": str(_window_seconds)})
        _issuance.append((now, project_id))


@router.post("/token", response_model=SpeechToken)
def issue_speech_token(project_id: UUID, response: Response, authorization: str | None = Header(default=None, alias="X-Project-Token")):
    if os.getenv("BRIEFREADY_MANAGED_SPEECH_ENABLED", "true").strip().lower() not in {"1", "true"}:
        raise HTTPException(status_code=404, detail="Managed speech is unavailable")
    owner = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, owner)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc

    region = os.getenv("AZURE_SPEECH_REGION", "").strip().lower()
    key = os.getenv("AZURE_SPEECH_KEY", "").strip()
    if not re.fullmatch(r"[a-z][a-z0-9]{1,31}", region) or not key:
        raise HTTPException(status_code=503, detail="Managed speech is unavailable")
    _reserve(project_id)
    try:
        with measure_stage("managed_speech_token", project_id):
            record_provider_attempt()
            upstream = httpx.post(f"https://{region}.api.cognitive.microsoft.com/sts/v1.0/issueToken",
                                  headers={"Ocp-Apim-Subscription-Key": key}, timeout=3.0)
            upstream.raise_for_status()
            token = upstream.text.strip()
            if not re.fullmatch(r"[A-Za-z0-9_./+=-]{1,8192}", token) or token == key:
                raise ValueError("Unexpected speech token")
    except (httpx.HTTPError, ValueError):
        raise HTTPException(status_code=503, detail="Managed speech is unavailable. Try browser speech or type.") from None
    response.headers["Cache-Control"] = "no-store"
    return SpeechToken(token=token, region=region)
