"""Owner-only conversation endpoints."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException
from sqlalchemy.exc import SQLAlchemyError

from briefready.api.common import engine, hidden_access_error, owner_token
from briefready.config import intelligence_upgrade_enabled
from briefready.conversation import (
    CandidateReview, ConversationHistory, ConversationLimit, ConversationSubmission, DoubtInput, DoubtPresentation, TurnInput,
    conversation_enabled, present_conversation_doubt, read_conversation, review_conversation_candidates, submit_conversation,
)
from briefready.conversation_intent import MainVoiceInput, MainVoiceIntent, classify_main_voice
from briefready.repository import ConflictError, NotFoundError
from briefready.review_doubt import ReviewDoubt, ReviewDoubtAnswer, ReviewDoubtInput, answer_review_doubt, change_reply_state, propose_review_doubt
from briefready.security import ProjectAccessDenied


router = APIRouter(prefix="/api/projects/{project_id}/conversation", tags=["conversation"])


def _conversation_token(authorization: str | None) -> str:
    if not conversation_enabled():
        raise HTTPException(status_code=404, detail="Conversation is unavailable")
    return owner_token(authorization)


@router.post("/{session_id}/main-intent", response_model=MainVoiceIntent)
def main_voice_intent(project_id: UUID, session_id: UUID, request: MainVoiceInput,
                      authorization: str | None = Header(default=None, alias="X-Project-Token")):
    token = _conversation_token(authorization)
    try:
        return classify_main_voice(engine(), project_id, token, request)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.get("/{session_id}", response_model=ConversationHistory)
def conversation_history(project_id: UUID, session_id: UUID, authorization: str | None = Header(default=None, alias="X-Project-Token"),
                         current_only: bool = False, question_id: UUID | None = None):
    token = _conversation_token(authorization)
    try:
        return read_conversation(engine(), project_id, session_id, token, current_only=current_only, question_id=question_id)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.post("/{session_id}/review-doubt", response_model=ReviewDoubt | None)
def review_doubt(project_id: UUID, session_id: UUID, request: ReviewDoubtInput,
                 authorization: str | None = Header(default=None, alias="X-Project-Token")):
    token = _conversation_token(authorization)
    try:
        return propose_review_doubt(engine(), project_id, token, request.expected_project_version)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.post("/{session_id}/review-doubt/{doubt_id}/answer")
def review_doubt_answer(project_id: UUID, session_id: UUID, doubt_id: UUID, request: ReviewDoubtAnswer,
                        authorization: str | None = Header(default=None, alias="X-Project-Token")):
    token = _conversation_token(authorization)
    try:
        return {"project_version": answer_review_doubt(engine(), project_id, doubt_id, token, request)}
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.post("/{session_id}/review-doubt/{doubt_id}/{action}", status_code=204)
def review_doubt_reply_state(project_id: UUID, session_id: UUID, doubt_id: UUID, action: Literal["show", "start", "skip"],
                             request: ReviewDoubtInput, authorization: str | None = Header(default=None, alias="X-Project-Token")):
    if not intelligence_upgrade_enabled():
        raise HTTPException(status_code=404, detail="Review reply controls are unavailable")
    token = _conversation_token(authorization)
    try:
        change_reply_state(engine(), project_id, doubt_id, token, request,
                           skip=action == "skip", show_only=action == "show")
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.post("/{session_id}/doubts/{question_id}", response_model=DoubtPresentation)
def conversation_doubt(project_id: UUID, session_id: UUID, question_id: UUID, request: DoubtInput,
                       authorization: str | None = Header(default=None, alias="X-Project-Token")):
    token = _conversation_token(authorization)
    try:
        return present_conversation_doubt(engine(), project_id, session_id, question_id, token, request.expected_project_version)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.post("/{session_id}/turns", response_model=ConversationSubmission)
def conversation_turn(project_id: UUID, session_id: UUID, request: TurnInput,
                      authorization: str | None = Header(default=None, alias="X-Project-Token")):
    token = _conversation_token(authorization)
    try:
        return submit_conversation(engine(), project_id, session_id, token, request)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ConversationLimit as exc:
        raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": "60"}) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.post("/{session_id}/turns/{turn_id}/review", response_model=ConversationSubmission)
def conversation_review(project_id: UUID, session_id: UUID, turn_id: UUID, request: CandidateReview,
                        authorization: str | None = Header(default=None, alias="X-Project-Token")):
    token = _conversation_token(authorization)
    try:
        return review_conversation_candidates(engine(), project_id, session_id, turn_id, token, request)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc
