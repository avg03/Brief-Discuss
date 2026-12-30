"""Admission and durable Azure spend reservations for temporary guest projects."""

from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import logging
import os

from sqlalchemy import func, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from briefready.db import session_scope
from briefready.models import ProjectRecord, TrialBudgetRecord, now_utc

logger = logging.getLogger(__name__)
# Upper allowance for chat framing in addition to the UTF-8 size of the whole text request.
_FRAMING_TOKENS = 1024


class TrialUnavailable(Exception):
    def __init__(self, code: str, message: str, status: int) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def budget_unavailable() -> TrialUnavailable:
    return TrialUnavailable("trial_unavailable", "The public trial is temporarily unavailable.", 503)


def budget_exhausted() -> TrialUnavailable:
    return TrialUnavailable("trial_budget_exhausted",
                            "The public trial budget cannot cover this step. You can still export a saved brief.", 429)


@dataclass(frozen=True)
class TrialSettings:
    budget_nanos: int
    input_nanos_per_token: int
    output_nanos_per_token: int
    max_output_tokens: int
    retention_hours: int
    active_projects: int

    @property
    def minimum_reservation(self) -> int:
        return _FRAMING_TOKENS * self.input_nanos_per_token + self.max_output_tokens * self.output_nanos_per_token


def _positive_amount(name: str, scale: int) -> int:
    value = Decimal(os.environ[name])
    if not value.is_finite() or not 0 < value <= 1_000_000:
        raise ValueError(name)
    scaled = value * scale
    if scaled != scaled.to_integral_value():
        raise ValueError(name)
    return int(scaled)


def _bounded_int(name: str, default: int, maximum: int) -> int:
    value = int(os.getenv(name, str(default)))
    if not 1 <= value <= maximum:
        raise ValueError(name)
    return value


def trial_settings() -> TrialSettings:
    try:
        return TrialSettings(
            budget_nanos=_positive_amount("BRIEFREADY_PUBLIC_TRIAL_BUDGET_USD", 10**9),
            input_nanos_per_token=_positive_amount("BRIEFREADY_PUBLIC_TRIAL_INPUT_USD_PER_MILLION", 1000),
            output_nanos_per_token=_positive_amount("BRIEFREADY_PUBLIC_TRIAL_OUTPUT_USD_PER_MILLION", 1000),
            max_output_tokens=_bounded_int("BRIEFREADY_PUBLIC_TRIAL_MAX_OUTPUT_TOKENS", 8192, 32768),
            retention_hours=_bounded_int("BRIEFREADY_PUBLIC_TRIAL_RETENTION_HOURS", 24, 720),
            active_projects=_bounded_int("BRIEFREADY_PUBLIC_TRIAL_ACTIVE_PROJECTS", 100, 1000),
        )
    except (KeyError, ValueError, InvalidOperation) as exc:
        raise budget_unavailable() from exc


@dataclass(frozen=True)
class TrialScope:
    engine: Engine
    expires_at: datetime


trial_scope: ContextVar[TrialScope | None] = ContextVar("public_trial_scope", default=None)


def utc_expiry(expires_at: datetime) -> datetime:
    return expires_at if expires_at.tzinfo is not None else expires_at.replace(tzinfo=timezone.utc)


def _has_headroom(row: TrialBudgetRecord | None, settings: TrialSettings, extra_nanos: int = 0) -> bool:
    if row is None or row.blocked:
        raise budget_unavailable()
    return row.charged_nanos + settings.minimum_reservation + extra_nanos <= settings.budget_nanos


def trial_has_headroom(engine: Engine, settings: TrialSettings, *, extra_nanos: int = 0) -> bool:
    with session_scope(engine) as session:
        return _has_headroom(session.get(TrialBudgetRecord, 1), settings, extra_nanos)


def admit_trial_project(session: Session, settings: TrialSettings) -> datetime:
    # Serialize project creation across workers. Hold the lock only through the project/source insert.
    row = session.get(TrialBudgetRecord, 1, with_for_update=True)
    if not _has_headroom(row, settings):
        raise budget_exhausted()
    now = now_utc()
    active = session.scalar(select(func.count()).select_from(ProjectRecord).where(ProjectRecord.trial_expires_at > now))
    if active >= settings.active_projects:
        raise TrialUnavailable("trial_capacity", "All public trial workspaces are in use. Try again later.", 429)
    return now + timedelta(hours=settings.retention_hours)


@dataclass(frozen=True)
class TrialReservation:
    engine: Engine
    settings: TrialSettings
    prompt_limit: int
    amount: int

    def settle(self, usage: object) -> None:
        if not isinstance(usage, dict):
            return
        prompt, completion, total = (usage.get(key) for key in ("prompt_tokens", "completion_tokens", "total_tokens"))
        if any(type(count) is not int or count < 0 for count in (prompt, completion, total)) or total != prompt + completion:
            return
        if prompt > self.prompt_limit or completion > self.settings.max_output_tokens:
            logger.error("public_trial_provider_usage_exceeded_reservation")
            values = {"blocked": True}
        else:
            cost = prompt * self.settings.input_nanos_per_token + completion * self.settings.output_nanos_per_token
            values = {"charged_nanos": TrialBudgetRecord.charged_nanos - (self.amount - cost)}
        try:
            with session_scope(self.engine) as session:
                session.execute(update(TrialBudgetRecord).where(TrialBudgetRecord.id == 1).values(**values))
        except SQLAlchemyError as exc:
            # The committed reservation remains charged if reconciliation cannot persist.
            raise budget_unavailable() from exc


def reserve_attempt(scope: TrialScope, settings: TrialSettings, payload_bytes: int) -> TrialReservation:
    if now_utc() >= scope.expires_at:
        raise TrialUnavailable("trial_expired", "This public trial project has expired.", 404)
    prompt_limit = payload_bytes + _FRAMING_TOKENS
    amount = prompt_limit * settings.input_nanos_per_token + settings.max_output_tokens * settings.output_nanos_per_token
    charge_trial(scope.engine, settings.budget_nanos, amount)
    return TrialReservation(scope.engine, settings, prompt_limit, amount)


def screening_charge_nanos() -> int:
    try:
        return _positive_amount("BRIEFREADY_PUBLIC_TRIAL_SCREENING_USD_PER_CALL", 10**9)
    except (KeyError, ValueError, InvalidOperation) as exc:
        raise budget_unavailable() from exc


def charge_trial(engine: Engine, budget_nanos: int, amount: int) -> None:
    if amount > budget_nanos:
        raise budget_exhausted()
    try:
        with session_scope(engine) as session:
            charged = session.execute(update(TrialBudgetRecord).where(
                TrialBudgetRecord.id == 1, TrialBudgetRecord.blocked.is_(False),
                TrialBudgetRecord.charged_nanos <= budget_nanos - amount,
            ).values(charged_nanos=TrialBudgetRecord.charged_nanos + amount).returning(TrialBudgetRecord.id)).scalar_one_or_none()
            if charged is None:
                row = session.get(TrialBudgetRecord, 1)
                if row is None or row.blocked:
                    raise budget_unavailable()
                raise budget_exhausted()
    except SQLAlchemyError as exc:
        raise budget_unavailable() from exc
