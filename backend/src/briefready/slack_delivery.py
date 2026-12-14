"""Explicit, owner-triggered Slack draft delivery."""

import os
from datetime import timedelta, timezone
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from briefready.models import (
    DecisionRecord,
    ProjectRecord,
    RequirementRecord,
    SlackDeliveryRecord,
    now_utc,
)
from briefready.repository import ConflictError, NotFoundError
from briefready.simulation_store import confirmed_features
from briefready.share_store import ShareAccessDenied, require_share_access
from briefready.workflow_metrics import logger


def webhook_url() -> str:
    value = os.getenv("SLACK_WEBHOOK_URL", "")
    if not value.startswith("https://hooks.slack.com/services/"):
        raise RuntimeError("Slack webhook is not configured")
    return value


def public_app_origin() -> str:
    value = os.getenv("PUBLIC_APP_URL", "").rstrip("/")
    parts = urlsplit(value)
    if (
        parts.scheme != "https" or not parts.hostname or parts.username or parts.password
        or parts.path or parts.query or parts.fragment
    ):
        raise RuntimeError("Public app URL is not configured as an HTTPS origin")
    return value


def _safe_slack(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("@", "＠")


def draft_summary(session: Session, project_id: UUID, *, share_link: str | None = None) -> str:
    confirmed = confirmed_features(session, project_id)
    requirements = list(session.scalars(select(RequirementRecord).where(RequirementRecord.project_id == project_id)))
    decisions = list(session.scalars(select(DecisionRecord).where(DecisionRecord.project_id == project_id)))
    unresolved = sum(item.status != "confirmed" for item in requirements) + sum(
        item.state != "answered" for item in decisions
    )
    lines = ["BriefReady project brief — draft", "Confirmed client scope:"]
    lines += [f"• {_safe_slack(item.text)}" for item in confirmed[:15]] or ["• No confirmed requirements yet"]
    if len(confirmed) > 15:
        lines.append(f"• {len(confirmed) - 15} more confirmed items in the brief")
    lines.append(f"Unresolved requirement/decision records: {unresolved}")
    lines.append("Draft summary only. Review the full brief before making commitments.")
    summary = "\n".join(lines)[:2500]
    return summary + (f"\nRead-only reviewed brief: {share_link}" if share_link else "")


def reserve_delivery(
    session: Session,
    project_id: UUID,
    *,
    expected_project_version: int,
    idempotency_key: str,
    share_id: UUID | None = None,
    share_token: str | None = None,
    app_origin: str | None = None,
) -> tuple[SlackDeliveryRecord, str | None]:
    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
    if project is None:
        raise NotFoundError("Project not found")
    existing = session.scalar(
        select(SlackDeliveryRecord).where(
            SlackDeliveryRecord.project_id == project_id,
            SlackDeliveryRecord.idempotency_key == idempotency_key,
        )
    )
    if existing is not None:
        if existing.project_version != expected_project_version or existing.share_id != share_id:
            raise ConflictError("Delivery key was used for another request")
        if existing.state == "pending" and existing.created_at.replace(tzinfo=timezone.utc) <= now_utc() - timedelta(seconds=30):
            existing.state = "unknown"
        return existing, None
    if project.version != expected_project_version:
        raise ConflictError("Project version changed; refresh before sharing")
    prior_send = session.scalar(select(SlackDeliveryRecord.id).where(
        SlackDeliveryRecord.project_id == project_id,
        SlackDeliveryRecord.project_version == expected_project_version,
        SlackDeliveryRecord.share_id == share_id,
        SlackDeliveryRecord.state.in_(("sent", "pending", "unknown")),
    ).limit(1))
    if prior_send is not None:
        logger.info("slack_duplicate_prevented project_id=%s execution_id=%s", project_id, prior_send)
        raise ConflictError("This version was already sent or may have been delivered. Check Slack before sending again.")
    recent = session.scalar(
        select(SlackDeliveryRecord.id)
        .where(
            SlackDeliveryRecord.project_id == project_id,
            SlackDeliveryRecord.created_at >= now_utc() - timedelta(minutes=1),
        )
        .limit(1)
    )
    if recent is not None:
        raise ConflictError("Wait one minute before another Slack delivery")
    share_link = None
    if share_id is not None:
        if share_token is None or app_origin is None:
            raise ConflictError("Share link is incomplete")
        try:
            brief = require_share_access(session, share_id, share_token)
        except ShareAccessDenied as exc:
            raise ConflictError("Share link is invalid or revoked") from exc
        if brief.project_id != project_id:
            raise ConflictError("Share does not belong to this project")
        share_link = f"{app_origin}/share/{share_id}#{share_token}"
    message = draft_summary(session, project_id, share_link=share_link)
    delivery = SlackDeliveryRecord(
        project_id=project_id,
        project_version=project.version,
        share_id=share_id,
        idempotency_key=idempotency_key,
        state="pending",
    )
    session.add(delivery)
    session.flush()
    return delivery, message


def post_to_slack(url: str, message: str) -> str:
    """Keep ambiguous transport outcomes separate from definite rejections."""
    try:
        with httpx.Client(timeout=5.0, follow_redirects=False) as client:
            response = client.post(url, json={"text": message, "mrkdwn": False})
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        return "retryable"
    except httpx.RequestError:
        return "unknown"  # A timeout may occur after Slack receives the message.
    if response.status_code == 200:
        return "sent"
    if response.status_code == 429:
        return "retryable"
    if response.status_code in {401, 403, 404, 410}:
        return "authorization_failed"
    if response.status_code >= 500 or response.status_code == 408:
        return "unknown"
    return "failed"
