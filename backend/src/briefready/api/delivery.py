"""Owner-only, explicitly confirmed external delivery."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.exc import SQLAlchemyError

from briefready.api.common import engine, hidden_access_error, owner_token
from briefready.db import session_scope
from briefready.models import SlackDeliveryRecord
from briefready.repository import ConflictError, NotFoundError
from briefready.security import ProjectAccessDenied, require_project_owner
from briefready.slack_delivery import post_to_slack, public_app_origin, reserve_delivery, webhook_url
from briefready.workflow_metrics import logger

router = APIRouter(prefix="/api/projects/{project_id}/delivery", tags=["delivery"])


class SlackSendRequest(BaseModel):
    confirm_send: Literal[True]
    expected_project_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=128)
    share_id: UUID | None = None
    share_token: str | None = Field(default=None, min_length=20, max_length=128)

    @model_validator(mode="after")
    def paired_share(self) -> "SlackSendRequest":
        if (self.share_id is None) != (self.share_token is None):
            raise ValueError("Share ID and token must be supplied together")
        return self


class SlackSendResponse(BaseModel):
    delivery_id: UUID
    state: str


@router.post("/slack", response_model=SlackSendResponse)
def send_slack_draft(
    project_id: UUID,
    request: SlackSendRequest,
    authorization: str | None = Header(default=None, alias="X-Project-Token"),
) -> SlackSendResponse:
    token = owner_token(authorization)
    try:
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
        try:
            url = webhook_url()
            app_origin = public_app_origin() if request.share_id is not None else None
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail="Slack delivery or public URL is not configured") from exc
        with session_scope(engine()) as session:
            require_project_owner(session, project_id, token)
            delivery, message = reserve_delivery(
                session,
                project_id,
                expected_project_version=request.expected_project_version,
                idempotency_key=request.idempotency_key,
                share_id=request.share_id,
                share_token=request.share_token,
                app_origin=app_origin,
            )
            delivery_id = delivery.id
            existing_state = delivery.state
        if message is None:
            return SlackSendResponse(delivery_id=delivery_id, state=existing_state)
        state = post_to_slack(url, message)
        if state != "sent":
            logger.info("slack_delivery_failed project_id=%s execution_id=%s code=%s", project_id, delivery_id, state)
        with session_scope(engine()) as session:
            row = session.get(SlackDeliveryRecord, delivery_id)
            if row is not None and row.state == "pending":
                row.state = state
        return SlackSendResponse(delivery_id=delivery_id, state=state)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc
