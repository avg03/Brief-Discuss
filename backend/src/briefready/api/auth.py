"""Sign-in and reusable invite/account authorization dependencies."""

from collections import deque
from collections.abc import AsyncIterator
import hmac
import math
from threading import BoundedSemaphore, Lock
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import InvalidTokenError
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from briefready.api.common import engine, hidden_access_error, owner_token
from briefready.auth import (
    account_enabled, check_password, decode_access_token, issue_access_token,
    normalize_username, password_version, token_settings,
)
from briefready.config import public_trial_enabled
from briefready.db import session_scope
from briefready.models import BriefShareRecord, ProjectRecord, UserRecord, now_utc
from briefready.public_trial import TrialScope, TrialUnavailable, screening_charge_nanos, trial_has_headroom, trial_scope, trial_settings, utc_expiry
from briefready.security import ProjectAccessDenied, require_project_owner

router = APIRouter(prefix="/api/auth", tags=["authentication"])
bearer = HTTPBearer(auto_error=False)

_LOGIN_WINDOW = 300
_PAIR_ATTEMPTS = 8
_SOURCE_ATTEMPTS = 30
_GLOBAL_ATTEMPTS = 120
_attempts: deque[tuple[float, str, str]] = deque()
_limit_lock = Lock()
_password_slots = BoundedSemaphore(2)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: SecretStr = Field(min_length=1, max_length=1024)


class Account(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    username: str
    role: Literal["admin", "judge"]


class LoginResponse(BaseModel):
    access_token: str = Field(repr=False)
    token_type: Literal["bearer"] = "bearer"
    expires_in: int
    account: Account


class TrialStatus(BaseModel):
    state: Literal["disabled", "open", "budget_exhausted", "unavailable"]
    retention_hours: int | None = None


def invalid_credentials() -> HTTPException:
    return HTTPException(401, detail={"code": "invalid_credentials", "message": "Invalid username or password."},
                         headers={"Cache-Control": "no-store"})


def _session_required() -> HTTPException:
    return HTTPException(401, detail={"code": "session_required", "message": "Sign in to continue."},
                         headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"})


def _settings() -> tuple[str, int]:
    try:
        return token_settings()
    except ValueError as exc:
        raise HTTPException(503, detail="Sign-in is temporarily unavailable.") from exc


def _auth_database_unavailable() -> HTTPException:
    return HTTPException(503, detail="Sign-in is temporarily unavailable.")


def _limit_login(source: str, username: str) -> None:
    with _limit_lock:
        now = monotonic()
        while _attempts and now - _attempts[0][0] >= _LOGIN_WINDOW:
            _attempts.popleft()
        source_times = [when for when, address, _ in _attempts if address == source]
        pair_times = [when for when, address, name in _attempts if address == source and name == username]
        oldest = max((
            times[0] for times, limit in (([item[0] for item in _attempts], _GLOBAL_ATTEMPTS),
                                         (source_times, _SOURCE_ATTEMPTS), (pair_times, _PAIR_ATTEMPTS))
            if len(times) >= limit
        ), default=None)
        if oldest is not None:
            raise HTTPException(429, detail="Too many sign-in attempts. Try again shortly.",
                                headers={"Retry-After": str(max(1, math.ceil(_LOGIN_WINDOW - (now - oldest)))),
                                         "Cache-Control": "no-store"})
        _attempts.append((now, source, username))


@router.get("/public-trial", response_model=TrialStatus)
def read_trial_status(response: Response) -> TrialStatus:
    response.headers["Cache-Control"] = "no-store"
    if not public_trial_enabled():
        return TrialStatus(state="disabled")
    try:
        settings = trial_settings()
        available = trial_has_headroom(engine(), settings, extra_nanos=screening_charge_nanos())
    except (TrialUnavailable, SQLAlchemyError, HTTPException):
        return TrialStatus(state="unavailable")
    return TrialStatus(state="open" if available else "budget_exhausted", retention_hours=settings.retention_hours)


@router.post("/login", response_model=LoginResponse)
def login(body: LoginRequest, request: Request, response: Response) -> LoginResponse:
    username = normalize_username(body.username)
    _limit_login(request.client.host if request.client else "unknown", username)
    secret, seconds = _settings()
    try:
        with session_scope(engine()) as session:
            user = session.scalar(select(UserRecord).where(UserRecord.username == username))
    except SQLAlchemyError as exc:
        raise _auth_database_unavailable() from exc
    if not _password_slots.acquire(blocking=False):
        raise HTTPException(429, detail="Sign-in is busy. Try again shortly.", headers={"Retry-After": "1"})
    try:
        if not check_password(body.password.get_secret_value(), user) or user is None:
            raise invalid_credentials()
        access_token = issue_access_token(user, secret, seconds)
    finally:
        _password_slots.release()
    response.headers["Cache-Control"] = "no-store"
    return LoginResponse(access_token=access_token, expires_in=seconds, account=Account.model_validate(user))


def require_account(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> Account:
    return _require_account(credentials)


def _require_account(credentials: HTTPAuthorizationCredentials | None) -> Account:
    if credentials is None or len(credentials.credentials) > 2048:
        raise _session_required()
    secret, _ = _settings()
    try:
        claims = decode_access_token(credentials.credentials, secret)
        account_id = UUID(claims["sub"])
        version = claims["pv"]
        if not isinstance(version, str) or not version.isascii() or len(version) != 64:
            raise ValueError
    except (InvalidTokenError, ValueError, TypeError) as exc:
        raise _session_required() from exc
    try:
        with session_scope(engine()) as session:
            user = session.get(UserRecord, account_id)
            if user is None or not account_enabled(user) or not hmac.compare_digest(version, password_version(user, secret)):
                raise _session_required()
            return Account.model_validate(user)
    except SQLAlchemyError as exc:
        raise _auth_database_unavailable() from exc


def workspace_account(request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> Account | None:
    if public_trial_enabled() and "Authorization" not in request.headers:
        return None
    return _require_account(credentials)


def require_invited_workspace(account: Annotated[Account | None, Depends(workspace_account)]) -> None:
    if account is None:
        raise _session_required()


def resolve_project_scope(request: Request, account: Annotated[Account | None, Depends(workspace_account)]) -> TrialScope | None:
    raw_project_id = request.path_params.get("project_id")
    if raw_project_id is None:
        return
    try:
        project_id = UUID(str(raw_project_id))
    except ValueError as exc:
        raise hidden_access_error() from exc
    token = owner_token(request.headers.get("X-Project-Token"))
    try:
        db = engine()
        with session_scope(db) as session:
            project = require_project_owner(session, project_id, token)
            if account is not None:
                if project.owner_account_id != account.id or project.trial_expires_at is not None:
                    raise hidden_access_error()
                return None
            if project.trial_expires_at is None or project.owner_account_id is not None:
                raise hidden_access_error()
            expiry = utc_expiry(project.trial_expires_at)
            if expiry <= now_utc():
                raise hidden_access_error()
            return TrialScope(db, expiry)
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, detail="Project database is unavailable.") from exc


async def require_project_account(response: Response,
                                  scope: Annotated[TrialScope | None, Depends(resolve_project_scope)]) -> AsyncIterator[None]:
    # Set the context in the ASGI task so synchronous route handlers inherit it.
    token = trial_scope.set(scope)
    if scope is not None:
        response.headers["Cache-Control"] = "private, no-store"
    try:
        yield
    finally:
        trial_scope.reset(token)


def require_shared_account(share_id: UUID, _: Annotated[Account, Depends(require_account)]) -> None:
    try:
        with session_scope(engine()) as session:
            assigned = session.scalar(select(ProjectRecord.owner_account_id).join(
                BriefShareRecord, BriefShareRecord.project_id == ProjectRecord.id,
            ).where(BriefShareRecord.id == share_id))
            if assigned is None:
                raise HTTPException(404, detail="Share not found")
    except SQLAlchemyError as exc:
        raise HTTPException(503, detail="Project database is unavailable.") from exc


@router.get("/me", response_model=Account)
def me(response: Response, account: Annotated[Account, Depends(require_account)]) -> Account:
    response.headers["Cache-Control"] = "no-store"
    return account
